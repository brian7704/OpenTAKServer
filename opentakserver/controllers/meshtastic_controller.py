import base64
import datetime
import json
import os
import traceback
import uuid
from xml.etree.ElementTree import Element, SubElement, tostring

import pika
import sqlalchemy.exc
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from google.protobuf.json_format import MessageToJson
from meshtastic import BROADCAST_NUM, mesh_pb2, mqtt_pb2, portnums_pb2, protocols
from pika.spec import Basic, BasicProperties, Channel

from opentakserver import meshtastic_tak_v2
from opentakserver.rabbitmq_client import RabbitMQClient
from opentakserver.extensions import db, logger, socketio
from opentakserver.models.CoT import CoT
from opentakserver.models.EUD import EUD
from opentakserver.models.Meshtastic import MeshtasticChannel
from opentakserver.models.Point import Point
from opentakserver.models.Team import Team
from opentakserver.proto import atak_pb2


class MeshtasticController(RabbitMQClient):
    def __init__(self, context):
        # Set up TAK V2 decoding before super().__init__() starts consuming from RabbitMQ
        self.tak_v2_seen = meshtastic_tak_v2.RecentKeys()
        self.tak_v2_codec = None
        try:
            self.tak_v2_codec = meshtastic_tak_v2.TakV2Codec()
        except meshtastic_tak_v2.TakV2Error as e:
            logger.warning(f"Meshtastic TAK V2 (ATAK_PLUGIN_V2) packets will be ignored: {e}")

        super().__init__(context)
        self.node_names = {}
        self.logger.info("Starting Meshtastic controller...")
        self.meshtastic_devices = {}
        self.get_euds()
        self.get_channels()

    def get_euds(self):
        with self.context:
            euds = self.db.session.execute(self.db.session.query(EUD)).scalars()
            for eud in euds:
                meshtastic_id = eud.meshtastic_id
                if not eud.meshtastic_id:
                    eud.meshtastic_id = int.from_bytes(os.urandom(4), "big")
                    self.db.session.add(eud)
                    self.db.session.commit()
                self.meshtastic_devices[eud.uid] = {
                    "hw_model": eud.device,
                    "long_name": eud.callsign,
                    "short_name": "",
                    "firmware_version": eud.version,
                    "last_lat": "0.0",
                    "last_lon": "0.0",
                    "battery": 0,
                    "meshtastic_id": "{:x}".format(eud.meshtastic_id),
                    "voltage": 0,
                    "uptime": 0,
                    "last_alt": "9999999.0",
                    "course": "0.0",
                    "speed": "0.0",
                    "team": "Cyan",
                    "role": "Team Member",
                    "uid": eud.uid,
                    "macaddr": eud.meshtastic_macaddr,
                }

    def get_channels(self):
        with self.context:
            channels = self.db.session.execute(self.db.session.query(MeshtasticChannel)).scalars()
            downlink_channels = {}
            for channel in channels:
                if channel.downlink_enabled:
                    downlink_channels[channel.name] = channel.psk
            self.context.app.config.update({"OTS_MESHTASTIC_DOWNLINK_CHANNELS": downlink_channels})

    def on_channel_open(self, channel):
        self.rabbit_channel = channel
        self.rabbit_channel.queue_declare(queue="meshtastic")
        self.rabbit_channel.queue_bind(exchange="amq.topic", queue="meshtastic", routing_key="#")
        self.rabbit_channel.basic_consume(
            queue="meshtastic", on_message_callback=self.on_message, auto_ack=True
        )
        self.rabbit_channel.add_on_close_callback(self.on_close)

    def decrypt(self, mp: mesh_pb2.MeshPacket, channel_name: str) -> mesh_pb2.MeshPacket:
        if channel_name not in self.context.app.config.get("OTS_MESHTASTIC_DOWNLINK_CHANNELS"):
            logger.error(
                f"{channel_name} not in {self.context.app.config.get('OTS_MESHTASTIC_DOWNLINK_CHANNELS')}"
            )
            return mp

        if not mp.HasField("encrypted"):
            self.logger.warning("Packet has no 'encrypted' field")
            return mp

        # Make a new MeshPacket with no encrypted field. The decoded field will be set after decryption.
        decrypted_mesh_packet = mesh_pb2.MeshPacket()
        setattr(decrypted_mesh_packet, "from", getattr(mp, "from"))
        decrypted_mesh_packet.to = mp.to
        decrypted_mesh_packet.channel = mp.channel
        decrypted_mesh_packet.id = mp.id
        decrypted_mesh_packet.rx_time = mp.rx_time
        decrypted_mesh_packet.rx_snr = mp.rx_snr
        decrypted_mesh_packet.hop_limit = mp.hop_limit
        decrypted_mesh_packet.want_ack = mp.want_ack
        decrypted_mesh_packet.priority = mp.priority
        decrypted_mesh_packet.rx_rssi = mp.rx_rssi
        decrypted_mesh_packet.delayed = mp.delayed
        decrypted_mesh_packet.via_mqtt = mp.via_mqtt
        decrypted_mesh_packet.hop_start = mp.hop_start
        decrypted_mesh_packet.public_key = mp.public_key
        decrypted_mesh_packet.pki_encrypted = mp.pki_encrypted
        decrypted_mesh_packet.next_hop = mp.next_hop
        decrypted_mesh_packet.relay_node = mp.relay_node
        decrypted_mesh_packet.tx_after = mp.tx_after
        decrypted_mesh_packet.transport_mechanism = mp.transport_mechanism

        psk = self.context.app.config.get("OTS_MESHTASTIC_DOWNLINK_CHANNELS")[channel_name]
        key_bytes = meshtastic_tak_v2.channel_key(psk)

        nonce = getattr(mp, "id").to_bytes(8, "little") + getattr(mp, "from").to_bytes(8, "little")
        cipher = Cipher(algorithms.AES(key_bytes), modes.CTR(nonce), backend=default_backend())
        decryptor = cipher.decryptor()
        decrypted_bytes = decryptor.update(getattr(mp, "encrypted")) + decryptor.finalize()

        data = mesh_pb2.Data()
        data.ParseFromString(decrypted_bytes)
        decrypted_mesh_packet.decoded.CopyFrom(data)

        self.logger.debug("Decryption successful")

        return decrypted_mesh_packet

    def on_message(
        self,
        unused_channel: Channel,
        basic_deliver: Basic.Deliver,
        properties: BasicProperties,
        body,
    ):
        # Don't process outgoing message from TAK EUDs to the Meshtastic Network, only messages from the Meshtastic
        # network to TAK EUDs
        if basic_deliver.routing_key.endswith("outgoing"):
            return

        # <root topic>.2.e.<channel>.<node id>, where the root topic can have several levels (msh.US)
        topic_levels = basic_deliver.routing_key.split(".")
        if len(topic_levels) < 4:
            return
        meshtastic_channel_name = topic_levels[-2]

        se = mqtt_pb2.ServiceEnvelope()

        try:
            se.ParseFromString(body)
            mp = se.packet
        except Exception as e:
            self.logger.error(f"ERROR: parsing service envelope: {str(e)}")
            self.logger.error(f"{body}")
            return

        meshtastic_id = getattr(mp, "from")
        meshtastic_id = f"{meshtastic_id:08x}"
        to_id = mp.to
        if to_id == BROADCAST_NUM:
            to_id = "all"
        else:
            to_id = f"{to_id:08x}"

        pn = portnums_pb2.PortNum.Name(mp.decoded.portnum)

        prefix = f"{mp.channel} [{meshtastic_id}->{to_id}] {pn}:"
        if mp.HasField("encrypted") and not mp.HasField("decoded"):
            try:
                mp = self.decrypt(mp, meshtastic_channel_name)
                pn = portnums_pb2.PortNum.Name(mp.decoded.portnum)
                prefix = f"{mp.channel} [{meshtastic_id}->{to_id}] {pn}:"
            except Exception as e:
                self.logger.warning(f"{prefix} could not be decrypted: {e}")
                self.logger.debug(traceback.format_exc())
                return

        handler = protocols.get(mp.decoded.portnum)
        if handler is None:
            if mp.decoded.portnum == portnums_pb2.PortNum.ATAK_PLUGIN_V2:
                try:
                    self.tak_v2(mp, meshtastic_id, to_id)
                except:
                    self.logger.error(traceback.format_exc())
                return

            try:
                if portnums_pb2.PortNum.Name(mp.decoded.portnum) == "ATAK_PLUGIN":
                    tak_packet = atak_pb2.TAKPacket()
                    tak_packet.ParseFromString(mp.decoded.payload)
                    self.protobuf_to_cot(tak_packet, meshtastic_id, to_id, pn, meshtastic_id)
                    self.logger.info(tak_packet)
            except:
                self.logger.error(traceback.format_exc())

            return

        if handler.protobufFactory is None:
            self.logger.debug(f"{prefix} {mp}")
            self.protobuf_to_cot(mp.decoded.payload, meshtastic_id, to_id, pn, meshtastic_id)
            self.logger.info(mp.decoded.payload)
        else:
            try:
                pb = handler.protobufFactory()
                pb.ParseFromString(mp.decoded.payload)
                p = MessageToJson(pb)
                if mp.decoded.portnum == portnums_pb2.PortNum.NODEINFO_APP:
                    self.node_names[getattr(mp, "from")] = pb.short_name
                    prefix = f"{mp.channel} [{meshtastic_id}->{to_id}] {pn}:"
                    self.rabbit_channel.queue_declare(queue=meshtastic_id)
                self.logger.debug(f"{prefix} {p}")
                self.protobuf_to_cot(pb, meshtastic_id, to_id, pn, meshtastic_id)
                self.logger.info(pb)
            except:
                self.logger.error(traceback.format_exc())

        # Forward this Meshtastic message to other Meshtastic channels which have downlink enabled
        for channel in self.context.app.config.get("OTS_MESHTASTIC_DOWNLINK_CHANNELS"):
            # Don't re-publish back to the same mesh
            if channel == meshtastic_channel_name:
                continue
            routing_key = "{}.2.e.{}.".format(
                self.context.app.config.get("OTS_MESHTASTIC_TOPIC"), channel
            )
            if not basic_deliver.routing_key.startswith(routing_key):
                self.rabbit_channel.basic_publish(
                    exchange="amq.topic",
                    routing_key=routing_key + "outgoing",
                    body=body,
                    properties=pika.BasicProperties(
                        expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                    ),
                )

    def cot(self, pb, from_id, to_id, portnum, how="m-g", cot_type="a-f-G-U-C", uid=None):
        if (
            not uid
            and from_id in self.meshtastic_devices
            and self.meshtastic_devices[from_id]["uid"]
        ):
            uid = self.meshtastic_devices[from_id]["uid"]
        elif not uid:
            uid = from_id

        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale = (
            datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

        event = Element(
            "event",
            {
                "how": how,
                "type": cot_type,
                "version": "2.0",
                "uid": uid,
                "start": now,
                "time": now,
                "stale": stale,
            },
        )

        SubElement(
            event,
            "point",
            {
                "ce": "9999999.0",
                "le": "9999999.0",
                "hae": str(self.meshtastic_devices[from_id]["last_alt"]),
                "lat": str(self.meshtastic_devices[from_id]["last_lat"]),
                "lon": str(self.meshtastic_devices[from_id]["last_lon"]),
            },
        )

        detail = SubElement(event, "detail")
        if portnum == "TEXT_MESSAGE_APP" or (portnum == "ATAK_PLUGIN" and pb.HasField("chat")):
            return event, detail
        else:
            SubElement(
                detail,
                "takv",
                {
                    "device": self.meshtastic_devices[from_id]["hw_model"],
                    "version": self.meshtastic_devices[from_id]["firmware_version"],
                    "platform": "Meshtastic",
                    "os": "Meshtastic",
                    "macaddr": self.meshtastic_devices[from_id]["macaddr"],
                    "meshtastic_id": self.meshtastic_devices[from_id]["meshtastic_id"],
                },
            )
            SubElement(
                detail,
                "contact",
                {"callsign": self.meshtastic_devices[from_id]["long_name"], "endpoint": "MQTT"},
            )
            SubElement(detail, "uid", {"Droid": self.meshtastic_devices[from_id]["long_name"]})
            SubElement(detail, "precisionlocation", {"altsrc": "GPS", "geopointsrc": "GPS"})
            SubElement(
                detail, "status", {"battery": str(self.meshtastic_devices[from_id]["battery"])}
            )
            SubElement(detail, "track", {"course": "0.0", "speed": "0.0"})
            SubElement(
                detail,
                "__group",
                {
                    "name": self.meshtastic_devices[from_id]["team"],
                    "role": self.meshtastic_devices[from_id]["role"],
                },
            )

        return event

    def insert_or_update_eud(self, uid: str, from_id: str, update_if_exists: bool = True):
        eud = EUD()
        eud.uid = uid
        eud.callsign = self.meshtastic_devices[from_id]["long_name"]
        eud.device = self.meshtastic_devices[from_id]["hw_model"]
        eud.os = "Meshtastic"
        eud.platform = "Meshtastic"
        eud.version = self.meshtastic_devices[from_id]["firmware_version"]
        eud.team_role = self.meshtastic_devices[from_id]["role"]
        eud.meshtastic_id = int(self.meshtastic_devices[from_id]["meshtastic_id"], 16)
        eud.meshtastic_macaddr = self.meshtastic_devices[from_id]["macaddr"]

        with self.context:
            socketio.emit("eud", eud.to_json(), namespace="/socket.io")

        with self.context:
            team = db.session.execute(
                db.session.query(Team).filter_by(name=self.meshtastic_devices[from_id]["team"])
            ).scalar()
            if team:
                eud.team_id = team.id

            try:
                db.session.add(eud)
                db.session.commit()
            except sqlalchemy.exc.IntegrityError:
                db.session.rollback()
                if update_if_exists:
                    db.session.execute(
                        sqlalchemy.update(EUD).where(EUD.uid == uid).values(**eud.serialize())
                    )
                    db.session.commit()

    def position(self, pb, from_id, to_id, portnum):
        try:
            if (
                portnum == "MAP_REPORT_APP"
                and pb.firmware_version != self.meshtastic_devices[from_id]["firmware_version"]
            ):
                try:
                    with self.context:
                        eud = self.db.session.execute(
                            self.db.session.query(EUD).filter_by(uid=from_id)
                        ).first()[0]
                        eud.version = pb.firmware_version
                        eud.device = pb.hw_model
                        eud.callsign = pb.long_name
                        self.db.session.add(eud)
                        self.db.session.commit()
                        if from_id not in self.meshtastic_devices:
                            self.meshtastic_devices[from_id] = {
                                "hw_model": "",
                                "long_name": f"Meshtastic {str(from_id)[-4:]}",
                                "short_name": str(from_id)[-4:],
                                "macaddr": "",
                                "firmware_version": "",
                                "last_lat": "0.0",
                                "last_lon": "0.0",
                                "battery": 0,
                                "meshtastic_id": "",
                                "voltage": 0,
                                "uptime": 0,
                                "last_alt": "9999999.0",
                                "course": "0.0",
                                "speed": "0.0",
                                "team": "Cyan",
                                "role": "Team Member",
                                "uid": None,
                            }

                        self.meshtastic_devices[from_id]["firmware_version"] = pb.firmware_version
                        self.meshtastic_devices[from_id]["hw_model"] = mesh_pb2.HardwareModel.Name(
                            pb.hw_model
                        )
                        self.meshtastic_devices[from_id]["long_name"] = (
                            pb.long_name or f"Meshtastic {str(from_id)}"
                        )
                        self.meshtastic_devices[from_id]["short_name"] = (
                            pb.short_name or str(from_id)[-4:]
                        )
                except BaseException as e:
                    self.logger.error(
                        "Failed to update {}'s firmware version: {}".format(from_id, e)
                    )

            self.meshtastic_devices[from_id]["last_lat"] = pb.latitude_i * 0.0000001
            self.meshtastic_devices[from_id]["last_lon"] = pb.longitude_i * 0.0000001
            self.meshtastic_devices[from_id]["last_alt"] = pb.altitude
            if portnum == "POSITION_APP":
                self.meshtastic_devices[from_id]["course"] = (
                    pb.ground_track if pb.ground_track else "0.0"
                )
                self.meshtastic_devices[from_id]["speed"] = (
                    pb.ground_speed if pb.ground_speed else "0.0"
                )

            self.add_meshtastic_eud(from_id, from_id)

            point = Point()
            # Like cot_parser, use the EUD's UID: the web UI's map moves an EUD's icon when a
            # point with that UID arrives
            point.uid = from_id
            point.device_uid = from_id
            point.latitude = self.meshtastic_devices[from_id]["last_lat"]
            point.longitude = self.meshtastic_devices[from_id]["last_lon"]
            point.hae = self.meshtastic_devices[from_id]["last_alt"]
            point.course = self.meshtastic_devices[from_id]["course"]
            point.speed = self.meshtastic_devices[from_id]["speed"]
            point.timestamp = datetime.datetime.now(tz=datetime.timezone.utc)
            point.point = f"POINT({self.meshtastic_devices[from_id]['last_lon']} {self.meshtastic_devices[from_id]['last_lat']})"

            with self.context:
                db.session.add(point)
                db.session.commit()

                socketio.emit("point", point.to_json(), namespace="/socket.io")

            return self.cot(pb, from_id, to_id, portnum)
        except BaseException as e:
            self.logger.error("Failed to create CoT: {}".format(str(e)))
            self.logger.error(traceback.format_exc())
            return

    def text_message(self, pb, from_id, to_id, portnum):
        callsign = from_id
        if from_id in self.meshtastic_devices:
            callsign = self.meshtastic_devices[from_id]["long_name"]

        chatroom = "All Chat Rooms"
        for meshtastic_device in self.meshtastic_devices:
            meshtastic_device = self.meshtastic_devices[meshtastic_device]
            if meshtastic_device["meshtastic_id"] == to_id:
                chatroom = meshtastic_device["uid"]
                break

        if from_id in self.meshtastic_devices and self.meshtastic_devices[from_id]["uid"]:
            from_uid = self.meshtastic_devices[from_id]["uid"]
        else:
            from_uid = from_id

        message_uid = str(uuid.uuid4())
        event, detail = self.cot(
            pb,
            from_uid,
            chatroom,
            portnum,
            how="h-g-i-g-o",
            cot_type="b-t-f",
            uid="GeoChat.{}.{}.{}".format(from_uid, chatroom, message_uid),
        )

        chat = SubElement(
            detail,
            "__chat",
            {
                "chatroom": chatroom,
                "groupOwner": "false",
                "id": chatroom,
                "messageId": message_uid,
                "parent": "RootContactGroup",
                "senderCallsign": callsign,
            },
        )
        SubElement(chat, "chatgrp", {"id": chatroom, "uid0": from_uid, "uid1": chatroom})
        SubElement(detail, "link", {"relation": "p-p", "type": "a-f-G-U-C", "uid": from_uid})
        remarks = SubElement(
            detail,
            "remarks",
            {
                "source": "BAO.F.ATAK.{}".format(from_uid),
                "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": chatroom,
            },
        )

        remarks.text = pb.decode("utf-8", "replace")

        return event

    def node_info(self, pb, from_id, to_id, portnum):
        if portnum == "ATAK_PLUGIN":
            uid = meshtastic_tak_v2.legacy_text(pb, pb.contact.device_callsign)
            self.meshtastic_devices[from_id]["uid"] = uid
            self.meshtastic_devices[from_id]["long_name"] = meshtastic_tak_v2.legacy_text(
                pb, pb.contact.callsign
            )
            self.meshtastic_devices[from_id]["short_name"] = uid[-4:]
            self.meshtastic_devices[from_id]["battery"] = pb.status.battery
            if pb.group.team != 0:
                self.meshtastic_devices[from_id]["team"] = atak_pb2.Team.Name(pb.group.team)
            if pb.group.role != 0:
                self.meshtastic_devices[from_id]["role"] = atak_pb2.MemberRole.Name(pb.group.role)

            self.insert_or_update_eud(uid, from_id)
        else:
            hw_model = mesh_pb2.HardwareModel.Name(pb.hw_model)
            self.meshtastic_devices[from_id]["hw_model"] = hw_model if hw_model else ""
            self.meshtastic_devices[from_id]["long_name"] = (
                str(pb.long_name) if pb.long_name else f"Meshtastic {str(from_id)[-4:]}"
            )
            self.meshtastic_devices[from_id]["short_name"] = (
                str(pb.short_name) if pb.short_name else str(from_id)[-4:]
            )
            # Kept apart from long_name and short_name, which hold the callsign of a TAK user
            # sending through this radio, so the node gets its names back when that user moves
            # to another radio
            self.meshtastic_devices[from_id]["node_long_name"] = self.meshtastic_devices[from_id][
                "long_name"
            ]
            self.meshtastic_devices[from_id]["node_short_name"] = self.meshtastic_devices[from_id][
                "short_name"
            ]
            self.meshtastic_devices[from_id]["macaddr"] = (
                base64.b64encode(pb.macaddr).decode("ascii") if pb.macaddr else ""
            )

            self.insert_or_update_eud(from_id, from_id)

        return self.cot(pb, from_id, to_id, portnum)

    def telemetry(self, pb, from_id, to_id, portnum):
        if pb.HasField("device_metrics"):
            self.meshtastic_devices[from_id]["battery"] = pb.device_metrics.battery_level
            self.meshtastic_devices[from_id]["voltage"] = pb.device_metrics.voltage
            self.meshtastic_devices[from_id]["uptime"] = pb.device_metrics.uptime_seconds
        elif pb.HasField("environment_metrics"):
            self.meshtastic_devices[from_id]["temperature"] = pb.environment_metrics.temperature
            self.meshtastic_devices[from_id][
                "relative_humidity"
            ] = pb.environment_metrics.relative_humidity
            self.meshtastic_devices[from_id][
                "barometric_pressure"
            ] = pb.environment_metrics.barometric_pressure
            self.meshtastic_devices[from_id][
                "gas_resistance"
            ] = pb.environment_metrics.gas_resistance
            self.meshtastic_devices[from_id]["voltage"] = pb.environment_metrics.voltage
            self.meshtastic_devices[from_id]["current"] = pb.environment_metrics.current
            self.meshtastic_devices[from_id]["iaq"] = pb.environment_metrics.iaq

    def atak_plugin(self, pb, from_id, to_id, portnum):
        self.node_info(pb, from_id, to_id, portnum)

        if pb.HasField("status"):
            self.meshtastic_devices[from_id]["battery"] = pb.status.battery

        if pb.HasField("pli"):
            self.meshtastic_devices[from_id]["last_lat"] = pb.pli.latitude_i * 0.0000001
            self.meshtastic_devices[from_id]["last_lon"] = pb.pli.longitude_i * 0.0000001
            self.meshtastic_devices[from_id]["last_alt"] = pb.pli.altitude
            self.meshtastic_devices[from_id]["course"] = pb.pli.course
            self.meshtastic_devices[from_id]["speed"] = pb.pli.speed
            return self.cot(pb, from_id, to_id, portnum)
        elif pb.HasField("chat"):
            self.logger.debug(
                "Got chat: {} {}->{}: {}".format(
                    meshtastic_tak_v2.legacy_text(pb, pb.chat.to),
                    from_id,
                    to_id,
                    meshtastic_tak_v2.legacy_text(pb, pb.chat.message),
                )
            )

            chatroom = meshtastic_tak_v2.legacy_text(pb, pb.chat.to)
            message_uid = str(uuid.uuid4())

            from_uid = sender_callsign = from_id
            if from_uid in self.meshtastic_devices:
                from_uid = self.meshtastic_devices[from_id]["uid"]
                sender_callsign = self.meshtastic_devices[from_id]["long_name"]

            uid = "GeoChat.{}.{}.{}".format(from_uid, chatroom, message_uid)

            event, detail = self.cot(
                pb, from_uid, to_id, portnum, how="h-g-i-g-o", cot_type="b-t-f", uid=uid
            )

            chat = SubElement(
                detail,
                "__chat",
                {
                    "chatroom": "All Chat Rooms",
                    "groupOwner": "false",
                    "id": chatroom,
                    "messageId": message_uid,
                    "parent": "RootContactGroup",
                    "senderCallsign": sender_callsign,
                },
            )
            SubElement(chat, "chatgrp", {"id": chatroom, "uid0": from_uid, "uid1": chatroom})
            SubElement(detail, "link", {"relation": "p-p", "type": "a-f-G-U-C", "uid": from_uid})
            remarks = SubElement(
                detail,
                "remarks",
                {
                    "source": "BAO.F.ATAK.{}".format(from_uid),
                    "time": datetime.datetime.now(datetime.timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "to": chatroom,
                },
            )
            remarks.text = meshtastic_tak_v2.legacy_text(pb, pb.chat.message)

            return event

    def ensure_meshtastic_device(self, from_id: str) -> dict:
        if from_id not in self.meshtastic_devices:
            self.meshtastic_devices[from_id] = {
                "hw_model": "",
                "long_name": f"Meshtastic {str(from_id)[-4:]}",
                "short_name": str(from_id)[-4:],
                "macaddr": "",
                "firmware_version": "",
                "last_lat": "0.0",
                "last_lon": "0.0",
                "battery": 0,
                "meshtastic_id": from_id,
                "voltage": 0,
                "uptime": 0,
                "last_alt": "9999999.0",
                "course": "0.0",
                "speed": "0.0",
                "team": "Cyan",
                "role": "Team Member",
                "uid": None,
            }
        return self.meshtastic_devices[from_id]

    def publish_tak_v2_message(self, exchange: str, routing_key: str, message: str):
        self.rabbit_channel.basic_publish(
            exchange=exchange,
            routing_key=routing_key,
            body=message,
            properties=pika.BasicProperties(
                expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
            ),
        )

    def tak_v2(self, mp: mesh_pb2.MeshPacket, from_id: str, to_id: str):
        """Handle an ATAK_PLUGIN_V2 (portnum 78) packet from Meshtastic firmware 2.8+.

        V2 packets carry markers, shapes, routes, CASEVAC, emergencies and tasks as
        well as PLI and GeoChat. Every type is routed to TAK clients in the
        Meshtastic group (or to the addressed users for directed traffic). Everything
        except PLI and deletes also goes to cot_parser so it is stored like CoT
        from any other EUD. PLI is stored here, as for other Meshtastic positions.
        Routing happens before any database work, so a database error never stops
        mesh traffic from reaching TAK clients.
        """
        if not self.tak_v2_codec:
            self.logger.debug(
                f"Ignoring ATAK_PLUGIN_V2 packet from {from_id}, meshtastic-tak is not available"
            )
            return

        # The same packet can arrive from several gateways, or again when the
        # sending radio retransmits a broadcast
        if mp.id and self.tak_v2_seen.seen((getattr(mp, "from"), mp.id)):
            self.logger.debug(
                f"Ignoring duplicate ATAK_PLUGIN_V2 packet {mp.id:08x} from {from_id}"
            )
            return

        try:
            decoded = self.tak_v2_codec.decode(mp.decoded.payload)
        except meshtastic_tak_v2.TakV2FragmentError:
            self.logger.debug(f"Ignoring fragmented ATAK_PLUGIN_V2 packet from {from_id}")
            return
        except meshtastic_tak_v2.TakV2Error as e:
            self.logger.warning(f"Failed to decode ATAK_PLUGIN_V2 packet from {from_id}: {e}")
            return

        self.logger.info(
            f"ATAK_PLUGIN_V2 {decoded.variant} {decoded.cot_type} {decoded.uid} from {from_id}"
        )
        self.logger.debug(decoded.xml)

        device = self.ensure_meshtastic_device(from_id)
        if decoded.is_pli:
            if decoded.packet.uid:
                self.tak_v2_release_uid(decoded.packet.uid, from_id)
            self.tak_v2_update_device(decoded, device)
        elif decoded.chat_sender_uid and (not device["uid"] or device["uid"] == from_id):
            # Learn which TAK user is behind this radio from their GeoChat
            device["uid"] = decoded.chat_sender_uid
            sender_callsign = decoded.packet.chat.to_callsign or decoded.callsign
            if sender_callsign:
                device["long_name"] = sender_callsign

        sender_uid = device["uid"] or from_id
        message = json.dumps({"uid": sender_uid, "cot": decoded.xml})

        self.publish_tak_v2_message("firehose", "", message)
        group = f"{self.context.app.config.get('OTS_MESHTASTIC_GROUP')}.OUT"
        if decoded.dest_callsigns:
            for callsign in decoded.dest_callsigns:
                self.publish_tak_v2_message("dms", callsign, message)
        elif decoded.variant == meshtastic_tak_v2.CHAT and not decoded.is_broadcast_chat:
            recipient, is_direct = self.tak_v2_chat_recipient(decoded.chatroom)
            if recipient:
                self.publish_tak_v2_message("dms", recipient, message)
            elif not is_direct:
                # A team or group chatroom
                self.publish_tak_v2_message("groups", group, message)
            else:
                self.logger.debug(f"No TAK client for direct message to {decoded.chatroom}")
        else:
            self.publish_tak_v2_message("groups", group, message)

        try:
            if decoded.is_pli:
                self.tak_v2_store_pli(decoded, sender_uid, from_id)
            elif decoded.is_delete:
                self.tak_v2_expire_deleted(decoded)
            else:
                # cot_parser stores CoT with a foreign key to the sender's EUD
                self.tak_v2_upsert_eud(sender_uid, from_id, update_mesh_owned=False)
                # Markers and GeoChat also reference their creator or sender, who may be a TAK
                # user OTS hasn't seen (for example someone re-sending another user's marker)
                for uid in self.tak_v2_referenced_uids(decoded) - {sender_uid}:
                    self.tak_v2_placeholder_eud(uid)
        except BaseException as e:
            with self.context:
                db.session.rollback()
            self.logger.error(f"Failed to store ATAK_PLUGIN_V2 data from {from_id}: {e}")
            self.logger.debug(traceback.format_exc())

        # A t-x-d-d delete would make cot_parser mark the sender's EUD as disconnected,
        # so it is only routed.
        if not decoded.is_pli and not decoded.is_delete:
            self.publish_tak_v2_message(
                "cot_parser",
                "cot_parser",
                json.dumps({"uid": sender_uid, "cot": decoded.xml, "from_meshtastic": True}),
            )

    def tak_v2_chat_recipient(self, chatroom: str) -> tuple:
        """Find the TAK UID a mesh GeoChat is addressed to.

        Returns (uid or None, is_direct). is_direct is False for team and group chatrooms,
        which go to the Meshtastic group instead.
        """
        node = meshtastic_tak_v2.node_number(chatroom)
        if node is not None:
            # Addressed to a Meshtastic node, which may be a TAK user OTS advertises on the mesh
            for device in self.meshtastic_devices.values():
                try:
                    if device["uid"] and int(device["meshtastic_id"], 16) == node:
                        return device["uid"], True
                except (TypeError, ValueError):
                    continue
            # A TAK client that connected after startup, which OTS also advertises on the mesh
            row = self.tak_v2_find_eud(sqlalchemy.select(EUD.uid).filter_by(meshtastic_id=node))
            return (row[0] if row else None), True

        if any(device["uid"] == chatroom for device in self.meshtastic_devices.values()):
            return chatroom, True
        if self.tak_v2_find_eud(sqlalchemy.select(EUD.uid).filter_by(uid=chatroom)):
            return chatroom, True
        if meshtastic_tak_v2.looks_like_tak_uid(chatroom):
            # A direct message to someone OTS hasn't seen. The dms exchange only delivers it
            # if that user is connected, so it never reaches anyone else.
            return chatroom, True
        return None, False

    def tak_v2_find_eud(self, statement):
        """Run an EUD lookup for routing. A database error counts as not found."""
        try:
            with self.context:
                return db.session.execute(statement).first()
        except sqlalchemy.exc.SQLAlchemyError as e:
            with self.context:
                db.session.rollback()
            self.logger.warning(f"EUD lookup failed while routing ATAK_PLUGIN_V2 traffic: {e}")
            return None

    def tak_v2_expire_deleted(self, decoded: meshtastic_tak_v2.DecodedTakV2):
        """Expire stored mesh CoT for an item deleted on the mesh, so it isn't replayed to EUDs."""
        uids = {decoded.uid} | set(meshtastic_tak_v2.linked_uids(decoded.xml))
        uids.discard("")
        if not uids:
            return
        with self.context:
            db.session.execute(
                sqlalchemy.update(CoT)
                .where(CoT.uid.in_(uids), CoT.from_meshtastic.is_(True))
                .values(stale=datetime.datetime.now(datetime.timezone.utc))
            )
            db.session.commit()

    @staticmethod
    def tak_v2_referenced_uids(decoded: meshtastic_tak_v2.DecodedTakV2) -> set:
        uids = set()
        if decoded.chat_sender_uid:
            uids.add(decoded.chat_sender_uid)
        if decoded.variant == "marker" and decoded.packet.marker.parent_uid:
            uids.add(decoded.packet.marker.parent_uid)
        return uids

    def tak_v2_placeholder_eud(self, uid: str):
        """Add a minimal EUD row for a TAK user known only from mesh traffic that names them."""
        with self.context:
            if db.session.execute(sqlalchemy.select(EUD.uid).filter_by(uid=uid)).first():
                return
            eud = EUD()
            eud.uid = uid
            eud.callsign = None
            eud.os = "Meshtastic"
            eud.platform = "Meshtastic"
            db.session.add(eud)
            db.session.commit()

    def tak_v2_release_uid(self, uid: str, from_id: str):
        """Stop treating other radios as uid's radio once uid's PLI arrives through from_id.

        A phone can be paired with a different radio, for example to set one up. Without
        this, the radio it left would go on sending its own positions as that TAK user's.
        """
        for node_id, device in self.meshtastic_devices.items():
            if node_id == from_id or device["uid"] != uid:
                continue
            device["uid"] = None
            device["long_name"] = device.get("node_long_name") or f"Meshtastic {node_id[-4:]}"
            device["short_name"] = device.get("node_short_name") or node_id[-4:]
            device["team"] = "Cyan"
            device["role"] = "Team Member"

    def tak_v2_update_device(self, decoded: meshtastic_tak_v2.DecodedTakV2, device: dict):
        packet = decoded.packet
        if packet.uid:
            device["uid"] = packet.uid
            device["short_name"] = packet.uid[-4:]
        if packet.callsign:
            device["long_name"] = packet.callsign
        if packet.team in meshtastic_tak_v2.TEAM_NAMES:
            device["team"] = meshtastic_tak_v2.TEAM_NAMES[packet.team]
        if packet.role in meshtastic_tak_v2.ROLE_NAMES:
            device["role"] = meshtastic_tak_v2.ROLE_NAMES[packet.role]
        if packet.battery:
            device["battery"] = packet.battery

        device["last_lat"] = packet.latitude_i * 0.0000001
        device["last_lon"] = packet.longitude_i * 0.0000001
        device["last_alt"] = packet.altitude
        # TAKPacketV2 carries speed in cm/s and course in hundredths of a degree
        device["speed"] = packet.speed / 100.0
        device["course"] = packet.course / 100.0

    def tak_v2_upsert_eud(self, uid: str, from_id: str, update_mesh_owned: bool):
        """Make sure an EUD row exists for a TAK user or node seen through ATAK_PLUGIN_V2.

        A row that isn't a Meshtastic one, such as a phone that is also connected to OTS
        directly, is left alone so its user, platform and status aren't overwritten.
        """
        with self.context:
            existing = db.session.execute(sqlalchemy.select(EUD).filter_by(uid=uid)).scalar()
            platform = existing.platform if existing is not None else None

        if existing is not None:
            if update_mesh_owned and platform == "Meshtastic":
                try:
                    self.insert_or_update_eud(uid, from_id)
                except sqlalchemy.exc.IntegrityError:
                    # Another EUD has this callsign, so this row keeps its current one
                    with self.context:
                        db.session.rollback()
            return

        self.add_meshtastic_eud(uid, from_id)

    def add_meshtastic_eud(self, uid: str, from_id: str):
        """Add an EUD row for uid, heard through radio from_id, unless it already has one.

        insert_or_update_eud() names the row after the radio's long_name, and callsigns must be
        unique. When the insert fails because another EUD already has that name (the radio's
        own node row, or the TAK user whose ATAK traffic came through the radio), the row is
        stored without a callsign so points and CoT referencing it can still be saved. A later
        NODEINFO or PLI fills the callsign in.
        """
        self.insert_or_update_eud(uid, from_id, False)

        with self.context:
            if db.session.execute(sqlalchemy.select(EUD.uid).filter_by(uid=uid)).first():
                return
            device = self.meshtastic_devices[from_id]
            eud = EUD()
            eud.uid = uid
            eud.callsign = None
            eud.device = device["hw_model"]
            eud.os = "Meshtastic"
            eud.platform = "Meshtastic"
            eud.version = device["firmware_version"]
            eud.team_role = device["role"]
            eud.meshtastic_id = int(device["meshtastic_id"], 16)
            eud.meshtastic_macaddr = device["macaddr"]
            db.session.add(eud)
            db.session.commit()

    def tak_v2_store_pli(self, decoded: meshtastic_tak_v2.DecodedTakV2, uid: str, from_id: str):
        self.tak_v2_upsert_eud(uid, from_id, update_mesh_owned=True)

        # Record that this EUD reaches the mesh through its own radio. cot_parser uses it to avoid
        # sending the EUD's traffic to the mesh a second time while it is also connected to OTS.
        with self.context:
            db.session.execute(
                sqlalchemy.update(EUD)
                .where(EUD.uid == uid)
                .values(last_mesh_pli=datetime.datetime.now(datetime.timezone.utc))
            )
            db.session.commit()

        packet = decoded.packet
        if packet.latitude_i == 0 and packet.longitude_i == 0:
            return

        device = self.meshtastic_devices[from_id]
        point = Point()
        # The web UI's map moves an EUD's icon when a point with the EUD's UID arrives
        point.uid = uid
        point.device_uid = uid
        point.latitude = device["last_lat"]
        point.longitude = device["last_lon"]
        point.hae = device["last_alt"]
        point.course = device["course"]
        point.speed = device["speed"]
        point.battery = packet.battery if packet.battery else None
        point.location_source = "GPS"
        point.timestamp = datetime.datetime.now(tz=datetime.timezone.utc)
        point.point = f"POINT({device['last_lon']} {device['last_lat']})"

        with self.context:
            db.session.add(point)
            db.session.commit()
            socketio.emit("point", point.to_json(), namespace="/socket.io")

    def protobuf_to_cot(self, pb, from_id, to_id, portnum, meshtastic_id):
        self.logger.debug(from_id + " " + to_id + " " + portnum + " " + meshtastic_id)
        event = None

        if from_id not in self.meshtastic_devices:
            self.meshtastic_devices[from_id] = {
                "hw_model": "",
                "long_name": f"Meshtastic {str(from_id)[-4:]}",
                "short_name": str(from_id)[-4:],
                "macaddr": "",
                "firmware_version": "",
                "last_lat": "0.0",
                "last_lon": "0.0",
                "battery": 0,
                "meshtastic_id": meshtastic_id,
                "voltage": 0,
                "uptime": 0,
                "last_alt": "9999999.0",
                "course": "0.0",
                "speed": "0.0",
                "team": "Cyan",
                "role": "Team Member",
                "uid": None,
            }

        if portnum == "MAP_REPORT_APP" or (portnum == "POSITION_APP" and pb.latitude_i):
            event = self.position(pb, from_id, to_id, portnum)
        elif portnum == "NODEINFO_APP":
            event = self.node_info(pb, from_id, to_id, portnum)
        elif portnum == "TEXT_MESSAGE_APP":
            event = self.text_message(pb, from_id, to_id, portnum)
        elif portnum == "ATAK_PLUGIN":
            event = self.atak_plugin(pb, from_id, to_id, portnum)
        elif portnum == "TELEMETRY_APP":
            self.telemetry(pb, from_id, to_id, portnum)

        try:
            if event:
                uid = self.meshtastic_devices[from_id]["uid"]
                if not uid:
                    uid = from_id
                message = json.dumps({"uid": uid, "cot": tostring(event).decode("utf-8")})

                self.rabbit_channel.basic_publish(
                    exchange="firehose",
                    routing_key="",
                    body=message,
                    properties=pika.BasicProperties(
                        expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                    ),
                )

                if portnum == "TEXT_MESSAGE_APP":
                    try:
                        if to_id == "all":
                            self.rabbit_channel.basic_publish(
                                exchange="groups",
                                routing_key=f"{self.context.app.config.get('OTS_MESHTASTIC_GROUP')}.OUT",
                                body=message,
                                properties=pika.BasicProperties(
                                    expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                                ),
                            )
                        else:
                            for meshtastic_device in self.meshtastic_devices:
                                meshtastic_device = self.meshtastic_devices[meshtastic_device]
                                if meshtastic_device["meshtastic_id"] == to_id:
                                    self.rabbit_channel.basic_publish(
                                        exchange="dms",
                                        routing_key=meshtastic_device["uid"],
                                        body=message,
                                        properties=pika.BasicProperties(
                                            expiration=self.context.app.config.get(
                                                "OTS_RABBITMQ_TTL"
                                            )
                                        ),
                                    )
                    except BaseException as e:
                        self.logger.error("Failed to publish chat message: {}".format(e))
                elif portnum == "ATAK_PLUGIN" and pb.HasField("chat"):
                    try:
                        to = meshtastic_tak_v2.legacy_text(pb, pb.chat.to)
                        if to in self.meshtastic_devices:
                            self.rabbit_channel.basic_publish(
                                exchange="dms", routing_key=to, body=message
                            )
                        else:
                            self.rabbit_channel.basic_publish(
                                exchange="groups",
                                routing_key=f"{self.context.app.config.get('OTS_MESHTASTIC_GROUP')}.OUT",
                                body=message,
                                properties=pika.BasicProperties(
                                    expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                                ),
                            )
                    except BaseException as e:
                        self.logger.error(
                            "Failed to publish chat message to {}: {}".format(
                                meshtastic_tak_v2.legacy_text(pb, pb.chat.to), e
                            )
                        )
                        self.logger.error(traceback.format_exc())
                else:
                    self.rabbit_channel.basic_publish(
                        exchange="groups",
                        routing_key=f"{self.context.app.config.get('OTS_MESHTASTIC_GROUP')}.OUT",
                        body=message,
                        properties=pika.BasicProperties(
                            expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )
        except BaseException as e:
            self.logger.error(str(e))
            self.logger.error(traceback.format_exc())
