import base64
import datetime
from datetime import timedelta, timezone
import logging
import os
import platform
import random
import sys
import time
import traceback
import uuid
from logging.handlers import TimedRotatingFileHandler
from xml.etree.ElementTree import tostring

import bleach
import colorlog
import flask_sqlalchemy
import pika
import sqlalchemy.exc
import yaml
from bs4 import BeautifulSoup
from flask import Flask, jsonify
from flask_security import SQLAlchemyUserDatastore
from flask_security.models import fsqla
from flask_socketio import SocketIO
from meshtastic import BROADCAST_NUM, mesh_pb2, mqtt_pb2, portnums_pb2
from opentakserver.models.GroupUser import GroupUser
from pika.channel import Channel
from sqlalchemy import exc, insert, select, update

from opentakserver.defaultconfig import DefaultConfig
from opentakserver.extensions import db, logger
from opentakserver.functions import *
from opentakserver.functions import datetime_from_iso8601_string
from opentakserver.models.Alert import Alert
from opentakserver.models.CasEvac import CasEvac
from opentakserver.models.Certificate import Certificate
from opentakserver.models.Chatrooms import Chatroom
from opentakserver.models.ChatroomsUids import ChatroomsUids
from opentakserver.models.CoT import CoT
from opentakserver.models.DataPackage import DataPackage
from opentakserver.models.DeviceProfiles import DeviceProfiles
from opentakserver.models.EUD import EUD
from opentakserver.models.EUDStats import EUDStats
from opentakserver.models.GeoChat import GeoChat
from opentakserver.models.Group import Group
from opentakserver.models.GroupMission import GroupMission
from opentakserver.models.Icon import Icon
from opentakserver.models.Marker import Marker
from opentakserver.models.Meshtastic import MeshtasticChannel
from opentakserver.models.Mission import Mission
from opentakserver.models.MissionChange import MissionChange, generate_mission_change_cot
from opentakserver.models.MissionContentMission import MissionContentMission
from opentakserver.models.MissionInvitation import MissionInvitation
from opentakserver.models.MissionLogEntry import MissionLogEntry
from opentakserver.models.MissionUID import MissionUID
from opentakserver.models.Point import Point
from opentakserver.models.RBLine import RBLine
from opentakserver.models.Team import Team
from opentakserver.models.VideoRecording import VideoRecording
from opentakserver.models.VideoStream import VideoStream
from opentakserver.models.WebAuthn import WebAuthn
from opentakserver.models.ZMIST import ZMIST
from opentakserver.models.CITrap import CITrap
from opentakserver.models.Federate import Federate
from opentakserver.models.FederateGroupMapping import FederateGroupMapping
from opentakserver.models.FederationConnection import FederationConnection
from opentakserver.models.FederateToken import FederateToken
from opentakserver.models.FederateGroups import FederateGroups
from opentakserver.models.FederationGroups import FederationGroups
from opentakserver.proto import atak_pb2
from opentakserver import meshtastic_tak_v2


class CoTController:

    def __init__(self, context, log, database, socket_io):
        self.context = context
        self.logger = log
        self.db: flask_sqlalchemy.SQLAlchemy = database
        self.socketio = socket_io

        self.exchanges = []

        self.rabbit_connection: pika.BlockingConnection = None
        self.rabbit_channel = None

        # Created on first use, only when OTS_MESHTASTIC_PUBLISH_MAP_ITEMS is enabled
        self.tak_v2_codec = None
        self.tak_v2_unavailable = False
        config = self.context.app.config
        self.map_item_throttle = meshtastic_tak_v2.MapItemThrottle(
            min_interval_seconds=config.get("OTS_MESHTASTIC_MAP_ITEM_INTERVAL", 300),
            changed_interval_seconds=config.get("OTS_MESHTASTIC_PUBLISH_INTERVAL", 30),
            max_per_minute=config.get("OTS_MESHTASTIC_MAP_ITEMS_PER_MINUTE", 10),
        )

    def run(self):
        rabbit_credentials = pika.PlainCredentials(
            app.config.get("OTS_RABBITMQ_USERNAME"), app.config.get("OTS_RABBITMQ_PASSWORD")
        )
        rabbit_host = app.config.get("OTS_RABBITMQ_SERVER_ADDRESS")
        self.rabbit_connection = pika.BlockingConnection(
            pika.ConnectionParameters(host=rabbit_host, credentials=rabbit_credentials)
        )
        self.rabbit_channel = self.rabbit_connection.channel()
        self.rabbit_channel.queue_declare(queue="cot_parser")
        self.rabbit_channel.queue_bind(
            exchange="cot_parser", queue="cot_parser", routing_key="cot_parser"
        )
        self.rabbit_channel.basic_qos(
            prefetch_count=self.context.app.config.get("OTS_RABBITMQ_PREFETCH")
        )
        self.rabbit_channel.basic_consume(
            queue="cot_parser", on_message_callback=self.on_message, auto_ack=False
        )
        if self.context.app.config.get("OTS_ENABLE_MESHTASTIC") and self.context.app.config.get(
            "OTS_MESHTASTIC_PUBLISH_MAP_ITEMS"
        ):
            self.rabbit_connection.call_later(15, self.flush_map_items_timer)
        self.rabbit_channel.start_consuming()

    def insert_cot(self, soup, event, uid, from_meshtastic=False):
        start = datetime_from_iso8601_string(event.attrs["start"])
        stale = datetime_from_iso8601_string(event.attrs["stale"])
        timestamp = datetime_from_iso8601_string(event.attrs["time"])

        # Assign CoT to a data sync mission
        dest = event.find("dest")
        mission_name = None
        if dest and "mission" in dest.attrs:
            mission_name = dest.attrs["mission"]

        with self.context:
            res = self.db.session.execute(
                insert(CoT).values(
                    how=event.attrs["how"],
                    type=event.attrs["type"],
                    sender_uid=uid,
                    timestamp=timestamp,
                    xml=str(soup),
                    start=start,
                    stale=stale,
                    mission_name=mission_name,
                    uid=event.attrs["uid"],
                    from_meshtastic=from_meshtastic,
                )
            )

            try:
                self.db.session.commit()
                return res.inserted_primary_key[0]
            except sqlalchemy.exc.IntegrityError:
                # When using MySQL it will raise IntegrityError when a new EUD connects and it doesn't exist yet in the EUDs table
                # We'll ignore this error and not insert this CoT so the EUD table can be populated
                return None

    def parse_point(self, event, uid, cot_id, publish_to_meshtastic=True):
        # hae = Height above the WGS ellipsoid in meters
        # ce = Circular 1-sigma or a circular area about the location in meters
        # le = Linear 1-sigma error or an altitude range about the location in meters
        point = event.find("point")
        if point and not point.attrs["lat"].startswith("999"):
            p = Point()
            p.uid = event.attrs["uid"]
            p.device_uid = uid
            p.ce = point.attrs["ce"]
            p.hae = point.attrs["hae"]
            p.le = point.attrs["le"]
            p.latitude = float(point.attrs["lat"])
            p.longitude = float(point.attrs["lon"])
            p.timestamp = datetime_from_iso8601_string(event.attrs["time"])
            p.cot_id = cot_id
            p.point = f"POINT({float(point.attrs['lon'])} {float(point.attrs['lat'])})"

            # We only really care about the rest of the data if there's a valid lat/lon
            if p.latitude == 0 and p.longitude == 0:
                return None

            track = event.find("track")
            if track:
                if "course" in track.attrs and track.attrs["course"] != "9999999.0":
                    p.course = track.attrs["course"]
                else:
                    p.course = 0

                if "speed" in track.attrs and track.attrs["speed"] != "9999999.0":
                    p.speed = track.attrs["speed"]
                else:
                    p.speed = 0

            # For TAK ICU and OpenTAK ICU CoT's with bearing from the compass
            sensor = event.find("sensor")
            if sensor:
                if "azimuth" in sensor.attrs:
                    p.azimuth = sensor.attrs["azimuth"]
                # Camera's field of view
                if "fov" in sensor.attrs:
                    p.fov = sensor.attrs["fov"]

            precision_location = event.find("precisionlocation")
            if precision_location and "geolocationsrc" in precision_location.attrs:
                p.location_source = precision_location.attrs["geolocationsrc"]
            elif precision_location and "altsrc" in precision_location.attrs:
                p.location_source = precision_location.attrs["altsrc"]
            elif event.attrs["how"] == "m-g":
                p.location_source = "GPS"

            status = event.find("status")
            if status:
                if "battery" in status.attrs:
                    p.battery = status.attrs["battery"]

            with self.context:
                res = self.db.session.execute(
                    insert(Point).values(
                        uid=p.uid,
                        device_uid=p.device_uid,
                        ce=p.ce,
                        hae=p.hae,
                        le=p.le,
                        latitude=p.latitude,
                        longitude=p.longitude,
                        timestamp=p.timestamp,
                        cot_id=cot_id,
                        location_source=p.location_source,
                        course=p.course,
                        speed=p.speed,
                        battery=p.battery,
                        fov=p.fov,
                        azimuth=p.azimuth,
                        point=p.point,
                    )
                )

                # iTAK sucks. Instead of sending mission CoTs with a <dest mission="mission_name"> tag, it sends a normal CoT and
                # makes a POST to /Marti/api/missions/mission_name/contents. The POST happens faster than the CoT can be received and parsed,
                # so we're left with a row in the mission_uids table without most of the details that come from the CoT. Fortunately
                # the mission_uids.uid field corresponds to the CoT's event UID, so the row in mission_uids can be updated here.
                usericon = event.find("usericon")
                color = event.find("color")
                contact = event.find("contact")

                iconset_path = None
                if usericon and "iconsetpath" in usericon.attrs:
                    iconset_path = usericon.attrs["iconsetpath"]
                elif usericon and "iconsetPath" in usericon.attrs:
                    iconset_path = usericon.attrs["iconsetPath"]

                cot_color = None
                if color and "argb" in color.attrs:
                    cot_color = color.attrs["argb"]
                if color and "value" in color.attrs:
                    cot_color = color.attrs["value"]

                callsign = None
                if contact and "callsign" in contact.attrs:
                    callsign = contact.attrs["callsign"]

                self.db.session.execute(
                    update(MissionUID)
                    .where(MissionUID.uid == event.attrs["uid"])
                    .values(
                        cot_type=event.attrs["type"],
                        latitude=p.latitude,
                        longitude=p.longitude,
                        iconset_path=iconset_path,
                        color=cot_color,
                        callsign=callsign,
                    )
                )

                self.db.session.commit()
                # Get the point from the DB with its related CoT
                p = self.db.session.execute(
                    select(Point).filter(Point.id == res.inserted_primary_key[0])
                ).first()[0]

                # This CoT is a position update for an EUD. Send it to socketio clients so it can be seen on the UI map
                # Not every EUD sends <takv>: OpenTAK ICU omits it, and so do non-ATAK clients that connect directly
                # to the server (e.g. Somewear's direct server connection) and CoT bridges/gateways. Those positions
                # reach ATAK/iTAK fine but never reached the UI's map. <contact> is what every EUD position carries.
                if event.find("takv") or event.find("__video") or event.find("contact") is not None:
                    self.socketio.emit("point", p.to_json(), namespace="/socket.io")

                # CoT that came from the mesh (publish_to_meshtastic=False) isn't sent back to it
                if publish_to_meshtastic and self.context.app.config.get("OTS_ENABLE_MESHTASTIC"):
                    try:
                        eud = self.db.session.execute(select(EUD).filter_by(uid=uid)).first()

                        if not eud:
                            return res.inserted_primary_key[0]

                        eud = eud[0]

                        # This EUD's own radio already puts its position on the mesh
                        if self.has_own_radio(eud):
                            return res.inserted_primary_key[0]

                        now = datetime.now(timezone.utc)
                        if eud.last_meshtastic_publish is None or (
                            now - eud.last_meshtastic_publish.replace(tzinfo=timezone.utc)
                        ).total_seconds() >= self.context.app.config.get(
                            "OTS_MESHTASTIC_PUBLISH_INTERVAL"
                        ):

                            self.logger.debug("publishing position to mesh")
                            try:
                                eud.last_meshtastic_publish = now
                                self.db.session.execute(
                                    update(EUD)
                                    .filter_by(uid=eud.uid)
                                    .values(last_meshtastic_publish=now)
                                )
                                self.db.session.commit()

                                if eud.platform != "Meshtastic":
                                    mesh_user = mesh_pb2.User()
                                    setattr(mesh_user, "id", "!{:x}".format(eud.meshtastic_id))
                                    mesh_user.hw_model = mesh_pb2.HardwareModel.PRIVATE_HW
                                    mesh_user.short_name = p.device_uid[-4:]

                                    contact = event.find("contact")
                                    if contact:
                                        mesh_user.long_name = contact.attrs["callsign"]

                                    # Rate limits how often to send NodeInfo messages
                                    if (
                                        now
                                        - eud.last_meshtastic_publish.replace(tzinfo=timezone.utc)
                                    ).total_seconds() >= self.context.app.config.get(
                                        "OTS_MESHTASTIC_NODEINFO_INTERVAL"
                                    ) * self.context.app.config.get(
                                        "OTS_MESHTASTIC_PUBLISH_INTERVAL"
                                    ):

                                        # Note to future self: The Meshtastic firmware expects a User payload when the Portnum is NodeInfo
                                        # DO NOT SEND A NODEINFO PAYLOAD!
                                        encoded_message = mesh_pb2.Data()
                                        encoded_message.portnum = portnums_pb2.NODEINFO_APP
                                        encoded_message.payload = mesh_user.SerializeToString()
                                        self.publish_to_meshtastic(
                                            self.get_protobuf(encoded_message, uid=p.device_uid)
                                        )

                                    position = mesh_pb2.Position()
                                    position.latitude_i = int(p.latitude / 0.0000001)
                                    position.longitude_i = int(p.longitude / 0.0000001)
                                    position.altitude = int(p.hae)
                                    position.timestamp = int(time.mktime(p.timestamp.timetuple()))
                                    position.ground_track = int(p.course) if p.course else 0
                                    position.ground_speed = (
                                        int(p.speed) if p.speed and p.speed >= 0 else 0
                                    )
                                    position.seq_number = 1
                                    position.precision_bits = 32

                                    encoded_message = mesh_pb2.Data()
                                    encoded_message.portnum = portnums_pb2.POSITION_APP
                                    encoded_message.payload = position.SerializeToString()
                                    self.publish_to_meshtastic(
                                        self.get_protobuf(encoded_message, uid=p.device_uid)
                                    )

                                    # Uncompressed so firmware 2.8 radios, which no longer
                                    # decompress portnum 72, can read it too
                                    tak_packet = atak_pb2.TAKPacket()
                                    tak_packet.is_compressed = False
                                    tak_packet.contact.device_callsign = (
                                        meshtastic_tak_v2.legacy_bytes(eud.uid)
                                    )
                                    tak_packet.contact.callsign = meshtastic_tak_v2.legacy_bytes(
                                        eud.callsign
                                    )
                                    tak_packet.group.team = (
                                        eud.team.name.replace(" ", "_") if eud.team else "Cyan"
                                    )
                                    tak_packet.group.role = (
                                        eud.team_role.replace(" ", "")
                                        if eud.team_role
                                        else "TeamMember"
                                    )
                                    tak_packet.status.battery = int(p.battery) if p.battery else 0
                                    tak_packet.pli.latitude_i = int(p.latitude / 0.0000001)
                                    tak_packet.pli.longitude_i = int(p.longitude / 0.0000001)
                                    tak_packet.pli.altitude = int(p.hae) if p.hae else 0
                                    tak_packet.pli.speed = int(p.speed) if p.speed else 0
                                    tak_packet.pli.course = int(p.course) if p.course else 0

                                    encoded_message = mesh_pb2.Data()
                                    encoded_message.portnum = portnums_pb2.ATAK_PLUGIN
                                    encoded_message.payload = tak_packet.SerializeToString()

                                    self.publish_to_meshtastic(
                                        self.get_protobuf(
                                            encoded_message, uid=eud.uid, from_id=eud.meshtastic_id
                                        )
                                    )
                            except BaseException as e:
                                self.logger.error(f"Failed to send publish message to mesh: {e}")
                                self.logger.debug(traceback.format_exc())

                    except BaseException as e:
                        logger.warning(f"Failed to publish Meshtastic message: {e}")
                        logger.debug(traceback.format_exc())

                return res.inserted_primary_key[0]

    def get_protobuf(
        self, payload, uid=None, from_id=None, to_id=BROADCAST_NUM, channel_id="LongFast"
    ):
        if uid and not from_id:
            try:
                eud = self.db.session.execute(
                    self.db.session.query(EUD).filter_by(uid=uid)
                ).first()[0]
                from_id = eud.meshtastic_id
            except:
                self.logger.error("Failed to find EUD {}, using random Meshtastic ID".format(uid))
                self.logger.debug(traceback.format_exc())
                from_id = random.getrandbits(32)

        message_id = random.getrandbits(32)
        mesh_packet = mesh_pb2.MeshPacket()
        mesh_packet.id = message_id

        try:
            setattr(mesh_packet, "from", int(from_id, 16))
        except BaseException as e:
            setattr(mesh_packet, "from", from_id)
        mesh_packet.to = to_id
        mesh_packet.want_ack = False
        mesh_packet.hop_limit = 3
        # Firmware 2.8 drops a packet whose hop_start is lower than its hop_limit as corrupt
        # (Router "pre-hop drop"), so a packet originating here must start with both equal,
        # as one originating on a radio does.
        mesh_packet.hop_start = mesh_packet.hop_limit
        mesh_packet.decoded.CopyFrom(payload)

        service_envelope = mqtt_pb2.ServiceEnvelope()
        service_envelope.packet.CopyFrom(mesh_packet)
        service_envelope.channel_id = channel_id
        service_envelope.gateway_id = "OpenTAKServer"

        return service_envelope

    def parse_geochat(self, event, cot_id, point_pk, publish_to_meshtastic=True):
        chat = event.find("__chat")
        if chat:
            chat_group = event.find("chatgrp")
            remarks = event.find("remarks")

            # Sometimes WinTAK seems to send GeoChat CoTs without remarks
            if not remarks:
                return

            chatroom = Chatroom()

            chatroom.name = chat.attrs["chatroom"]
            chatroom.id = chat.attrs["id"]
            chatroom.parent = chat.attrs["parent"] if "parent" in chat.attrs else None

            with self.context:
                try:
                    self.db.session.add(chatroom)
                    self.db.session.commit()
                except exc.IntegrityError:
                    self.db.session.rollback()

            geochat = GeoChat()

            geochat.uid = event.attrs["uid"]
            geochat.chatroom_id = chat.attrs["id"]
            geochat.sender_uid = chat_group.attrs["uid0"]
            geochat.remarks = remarks.text
            geochat.timestamp = datetime_from_iso8601_string(remarks.attrs["time"])
            geochat.point_id = point_pk
            geochat.cot_id = cot_id

            with self.context:
                try:
                    self.db.session.add(geochat)
                    self.db.session.commit()
                except exc.IntegrityError:
                    # TODO: Check if remarks can be edited and if so do an update here
                    self.db.session.rollback()

            # GeoChat that came from the mesh (publish_to_meshtastic=False) isn't sent back to it
            if publish_to_meshtastic and self.context.app.config.get("OTS_ENABLE_MESHTASTIC"):
                try:
                    with self.context:
                        from_eud = self.db.session.execute(
                            self.db.session.query(EUD).filter_by(uid=chat_group.attrs["uid0"])
                        ).first()[0]

                        # Uncompressed so firmware 2.8 radios, which no longer
                        # decompress portnum 72, can read it too
                        tak_packet = atak_pb2.TAKPacket()
                        tak_packet.contact.device_callsign = meshtastic_tak_v2.legacy_bytes(
                            chat_group.attrs["uid0"]
                        )
                        tak_packet.contact.callsign = meshtastic_tak_v2.legacy_bytes(
                            from_eud.callsign
                        )
                        tak_packet.chat.message = meshtastic_tak_v2.legacy_bytes(remarks.text)
                        tak_packet.group.team = from_eud.team.name.replace(" ", "_")
                        tak_packet.group.role = from_eud.team_role.replace(" ", "")
                        tak_packet.is_compressed = False

                        send_meshtastic_text = False
                        dest = event.find("dest")
                        if (
                            dest
                            and "callsign" in dest.attrs
                            and dest.attrs["callsign"] == chat.attrs["chatroom"]
                        ):
                            # This is a DM
                            to = chat.attrs["id"]
                            try:
                                # DM to a Meshtastic device
                                to_id = int(to, 16)
                                send_meshtastic_text = True
                            except:
                                # DM to an EUD running the Meshtastic ATAK Plugin
                                to_id = BROADCAST_NUM

                            tak_packet.chat.to = meshtastic_tak_v2.legacy_bytes(to)
                        else:
                            # This goes to a chat room
                            to = chat.attrs["chatroom"]
                            to_id = BROADCAST_NUM
                            tak_packet.chat.to = meshtastic_tak_v2.legacy_bytes(to)

                            # By only sending a Meshtastic Data packet and not a TAK Packet, both the Meshtastic app
                            # and the Meshtastic ATAK plugin will receive the message
                            send_meshtastic_text = to == "All Chat Rooms"

                        if not send_meshtastic_text and meshtastic_tak_v2.fit_legacy_chat(
                            tak_packet
                        ):
                            self.logger.warning(
                                "Shortened a GeoChat to fit in one Meshtastic packet"
                            )

                        if send_meshtastic_text:
                            self.logger.debug("Publishing text to Meshtastic devices")
                            # Publish again for Meshtastic devices without the ATAK Plugin
                            encoded_message = mesh_pb2.Data()
                            encoded_message.portnum = portnums_pb2.TEXT_MESSAGE_APP
                            encoded_message.payload = remarks.text.encode("utf-8")
                            self.publish_to_meshtastic(
                                self.get_protobuf(
                                    encoded_message, to_id=to_id, from_id=from_eud.meshtastic_id
                                )
                            )
                        else:
                            # Publish once for EUDs using the Meshtastic ATAK Plugin
                            encoded_message = mesh_pb2.Data()
                            encoded_message.portnum = portnums_pb2.ATAK_PLUGIN
                            encoded_message.payload = tak_packet.SerializeToString()

                            self.publish_to_meshtastic(
                                self.get_protobuf(
                                    encoded_message, from_id=from_eud.meshtastic_id, to_id=to_id
                                )
                            )

                except BaseException as e:
                    self.logger.error("Failed to publish MQTT message: {}".format(e))
                    self.logger.debug(traceback.format_exc())

            for attr in chat_group.attrs:
                if attr.startswith("uid") and attr != "uid":

                    if (
                        "groupOwner" in chat.attrs
                        and chat.attrs["groupOwner"].lower() == "true"
                        and attr == "uid0"
                    ):
                        with self.context:
                            self.db.session.execute(
                                update(Chatroom)
                                .where(Chatroom.id == chat.attrs["id"])
                                .values(group_owner=chat_group.attrs[attr])
                            )
                            self.db.session.commit()

                    chatroom_uid = ChatroomsUids()
                    chatroom_uid.chatroom_id = chat.attrs["id"]
                    chatroom_uid.uid = chat_group.attrs[attr]

                    with self.context:
                        try:
                            self.db.session.add(chatroom_uid)
                            self.db.session.commit()
                            self.logger.debug(
                                "add {} to chatroom {}".format(
                                    chatroom_uid.uid, chatroom_uid.chatroom_id
                                )
                            )
                        except exc.IntegrityError:
                            self.db.session.rollback()

    def parse_video(self, event, cot_pk):
        video = event.find("__video")
        if video:
            self.logger.debug("Got video stream")
            connection_entry = video.find("ConnectionEntry")
            if not connection_entry:
                return

            path = connection_entry.attrs["path"]
            if path.startswith("/"):
                path = path[1:]

            v = VideoStream()
            v.network_timeout = connection_entry.attrs["networkTimeout"]
            v.uid = connection_entry.attrs["uid"]
            v.path = path
            v.protocol = connection_entry.attrs["protocol"]
            v.buffer_time = connection_entry.attrs["bufferTime"]
            v.port = connection_entry.attrs["port"]
            v.rover_port = connection_entry.attrs["roverPort"]
            v.rtsp_reliable = connection_entry.attrs["rtspReliable"]
            v.ignore_embedded_klv = connection_entry.attrs["ignoreEmbeddedKLV"].lower() == "true"
            v.alias = connection_entry.attrs["alias"]
            v.cot_id = cot_pk
            v.generate_xml(connection_entry.attrs["address"])

            with self.context:
                try:
                    self.db.session.add(v)
                    self.db.session.commit()
                    self.logger.debug("Added video")
                except exc.IntegrityError as e:
                    self.db.session.rollback()
                    self.db.session.execute(
                        update(VideoStream)
                        .where(VideoStream.uid == connection_entry.attrs["uid"])
                        .values(
                            network_timeout=connection_entry.attrs["networkTimeout"],
                            protocol=connection_entry.attrs["protocol"],
                            buffer_time=connection_entry.attrs["bufferTime"],
                            # address=connection_entry.attrs['address'],
                            port=connection_entry.attrs["port"],
                            rover_port=connection_entry.attrs["roverPort"],
                            rtsp_reliable=connection_entry.attrs["rtspReliable"],
                            ignore_embedded_klv=(
                                connection_entry.attrs["ignoreEmbeddedKLV"].lower() == "true"
                            ),
                            alias=connection_entry.attrs["alias"],
                            xml=v.xml,
                        )
                    )

                    self.db.session.commit()

    def parse_alert(self, event, uid, point_pk, cot_pk):
        emergency = event.find("emergency")
        if emergency:
            if "type" in emergency.attrs:
                emergency_type = emergency.attrs["type"]
                alert = Alert()
                alert.sender_uid = uid
                alert.uid = event.attrs["uid"]
                alert.start_time = datetime_from_iso8601_string(event.attrs["start"])
                alert.point_id = point_pk
                alert.alert_type = emergency_type
                alert.cot_id = cot_pk

                with self.context:
                    self.db.session.add(alert)
                    self.db.session.commit()
                    self.socketio.emit("alert", alert.to_json(), namespace="/socket.io")
            elif "cancel" in emergency.attrs:
                with self.context:
                    try:
                        alert = self.db.session.execute(
                            Alert.query.filter(
                                Alert.cancel_time == None, Alert.sender_uid == uid
                            ).order_by(Alert.start_time.desc())
                        ).first()[0]
                        alert.cancel_time = datetime_from_iso8601_string(event.attrs["start"])
                        self.db.session.commit()
                        self.socketio.emit("alert", alert.to_json(), namespace="/socket.io")
                    except BaseException as e:
                        self.logger.error("Failed to set alert cancel time: {}".format(e))
                        self.logger.debug(traceback.format_exc())

    # Older ATAK versions, and Meshtastic's TAK V2 rebuild of a CASEVAC, use these spellings
    CASEVAC_ATTRIBUTE_ALIASES = {
        "non_us_military": "nonus_military",
        "non_us_civilian": "nonus_civilian",
    }
    # Newer ATAK and iTAK send these as numbers, which is what the casevac table stores. Older
    # clients and Meshtastic's TAK V2 rebuild send the names. Same mapping as TAKPacket-SDK.
    CASEVAC_ENUM_NAMES = {
        "hlz_marking": {
            "Panels": 1,
            "Pyro": 2,
            "Pyrotechnic": 2,
            "Smoke": 3,
            "None": 4,
            "Other": 5,
        },
        "security": {
            "N": 1,
            "No Enemy": 1,
            "P": 2,
            "Possible Enemy": 2,
            "E": 3,
            "Enemy In Area": 3,
            "X": 4,
            "Enemy In Armed Contact": 4,
        },
    }

    @staticmethod
    def typed_attrs(model, raw: dict, aliases=None, enum_names=None, skip=()) -> dict:
        """Map XML attributes onto a model's columns, converted to each column's type.

        An attribute without a column, or a value that can't be converted, is left out
        instead of failing the whole insert.
        """
        columns = model.__table__.columns
        attrs = {}
        for name, value in raw.items():
            name = (aliases or {}).get(name, name)
            if name not in columns or name in skip:
                continue
            value = (enum_names or {}).get(name, {}).get(value, value)
            try:
                python_type = columns[name].type.python_type
            except NotImplementedError:
                python_type = str
            if python_type is bool:
                if str(value).lower() not in ("true", "false"):
                    continue
                value = str(value).lower() == "true"
            elif python_type is int:
                try:
                    value = int(value)
                except ValueError:
                    continue
            elif python_type is float:
                try:
                    value = float(value)
                except ValueError:
                    continue
            attrs[name] = value
        return attrs

    def casevac_attrs(self, event, medevac) -> dict:
        """<_medevac_> attributes for the casevac table. The title is required, so a sparse
        CASEVAC (such as one rebuilt from the mesh) gets the contact callsign or event UID."""
        attrs = self.typed_attrs(
            CasEvac,
            medevac.attrs,
            self.CASEVAC_ATTRIBUTE_ALIASES,
            self.CASEVAC_ENUM_NAMES,
            skip=("id", "uid", "sender_uid", "timestamp", "point_id", "cot_id"),
        )
        if not attrs.get("title"):
            contact = event.find("contact")
            if contact and contact.attrs.get("callsign"):
                attrs["title"] = contact.attrs["callsign"]
            else:
                attrs["title"] = event.attrs["uid"]
        return attrs

    def parse_casevac(self, event, uid, point_pk, cot_pk):
        medevac = event.find("_medevac_")
        if medevac:
            zmist = medevac.find("zMist")

            attrs = self.casevac_attrs(event, medevac)

            with self.context:
                try:
                    self.db.session.execute(
                        insert(CasEvac).values(
                            timestamp=datetime_from_iso8601_string(event.attrs["start"]),
                            sender_uid=uid,
                            uid=event.attrs["uid"],
                            point_id=point_pk,
                            cot_id=cot_pk,
                            **attrs,
                        )
                    )

                    if zmist:
                        self.db.session.execute(
                            insert(ZMIST).values(
                                casevac_uid=event.attrs["uid"],
                                **self.typed_attrs(ZMIST, zmist.attrs, skip=("id", "casevac_uid")),
                            )
                        )
                except exc.IntegrityError as e:
                    self.db.session.rollback()
                    self.db.session.execute(
                        update(CasEvac).where(CasEvac.uid == event.attrs["uid"]).values(**attrs)
                    )

                    if zmist:
                        self.db.session.execute(
                            update(ZMIST)
                            .where(CasEvac.uid == event.attrs["uid"])
                            .values(
                                **self.typed_attrs(ZMIST, zmist.attrs, skip=("id", "casevac_uid"))
                            )
                        )
                self.db.session.commit()

                try:
                    casevac: CasEvac = self.db.session.execute(
                        self.db.session.query(CasEvac).filter_by(uid=event.attrs["uid"])
                    ).first()[0]
                    self.socketio.emit("casevac", casevac.to_json(), namespace="/socket.io")
                except BaseException as e:
                    self.logger.error(f"Failed to emit CasEvac: {e}")
                    self.logger.debug(traceback.format_exc())

    def parse_marker(self, event, uid, point_pk, cot_pk):
        if (
            (
                re.match("^a-[fhupansjk]-[ZPAGSUF]", event.attrs["type"])
                or
                # Spot map
                re.match("^b-m-p", event.attrs["type"])
            )
            and
            # Don't worry about EUD location updates
            not event.find("takv")
            and (not event.find("contact") or "endpoint" not in event.find("contact").attrs)
            and
            # Ignore video streams from sources like OpenTAK ICU
            event.attrs["type"] != "b-m-p-s-p-loc"
        ):

            try:
                marker = Marker()
                marker.uid = event.attrs["uid"]
                marker.affiliation = get_affiliation(event.attrs["type"])
                marker.battle_dimension = get_battle_dimension(event.attrs["type"])
                marker.mil_std_2525c = cot_type_to_2525c(event.attrs["type"])

                detail = event.find("detail")
                icon = None

                if detail:
                    for tag in detail.find_all():
                        if "readiness" in tag.attrs:
                            marker.readiness = tag.attrs["readiness"] == "true"
                        if "argb" in tag.attrs:
                            marker.argb = tag.attrs["argb"]
                            marker.color_hex = marker.color_to_hex()
                        if tag.name == "contact":
                            marker.callsign = tag.attrs["callsign"]
                        if "iconsetpath" in tag.attrs:
                            marker.iconset_path = tag.attrs["iconsetpath"]
                            if marker.iconset_path.lower().endswith(".png"):
                                with self.context:
                                    filename = marker.iconset_path.split("/")[-1]

                                    try:
                                        icon = self.db.session.execute(
                                            self.db.session.query(Icon).filter(
                                                Icon.filename == filename
                                            )
                                        ).first()[0]
                                        marker.icon_id = icon.id
                                    except:
                                        icon = self.db.session.execute(
                                            self.db.session.query(Icon).filter(
                                                Icon.filename == "marker-icon.png"
                                            )
                                        ).first()
                                        if icon is None:
                                            marker.icon_id = None
                                        else:
                                            marker.icon_id = icon.id
                            elif not marker.mil_std_2525c:
                                with self.context:
                                    icon = self.db.session.execute(
                                        self.db.session.query(Icon).filter(
                                            Icon.filename == "marker-icon.png"
                                        )
                                    ).first()[0]
                                    marker.icon_id = icon.id

                        if "altsrc" in tag.attrs:
                            marker.location_source = tag.attrs["altsrc"]

                link = event.find("link")
                if link:
                    marker.parent_callsign = (
                        link.attrs["parent_callsign"] if "parent_callsign" in link.attrs else None
                    )
                    marker.production_time = (
                        link.attrs["production_time"]
                        if "production_time" in link.attrs
                        else iso8601_string_from_datetime(datetime.now(timezone.utc))
                    )
                    marker.relation = link.attrs["relation"] if "relation" in link.attrs else None
                    marker.relation_type = (
                        link.attrs["relation_type"] if "relation_type" in link.attrs else None
                    )
                    marker.parent_uid = link.attrs["uid"] if "uid" in link.attrs else None
                else:
                    marker.production_time = iso8601_string_from_datetime(
                        datetime.now(timezone.utc)
                    )

                marker.point_id = point_pk
                marker.cot_id = cot_pk

                with self.context:
                    try:
                        self.db.session.add(marker)
                        self.db.session.commit()
                        self.logger.debug("added marker")
                    except exc.IntegrityError:
                        self.db.session.rollback()
                        self.db.session.execute(
                            update(Marker)
                            .where(Marker.uid == marker.uid)
                            .values(
                                point_id=marker.point_id,
                                icon_id=marker.icon_id,
                                **marker.serialize(),
                            )
                        )
                        self.db.session.commit()
                        self.logger.debug("updated marker")
                        marker = self.db.session.execute(
                            self.db.session.query(Marker).filter(Marker.uid == marker.uid)
                        ).first()[0]

                    self.socketio.emit("marker", marker.to_json(), namespace="/socket.io")

            except BaseException as e:
                self.logger.error("Failed to parse marker: {}".format(e))
                self.logger.debug(traceback.format_exc())

    def parse_rbline(self, event, uid, point_pk, cot_pk):
        if re.match("^u-rb", event.attrs["type"]):
            self.logger.debug("Got an R&B line")
            rb_line = RBLine()

            detail = event.find("detail")
            if detail:
                rb_line.uid = event.attrs["uid"]
                rb_line.sender_uid = uid
                rb_line.timestamp = datetime_from_iso8601_string(event.attrs["start"])
                rb_line.point_id = point_pk
                rb_line.cot_id = cot_pk

                for tag in detail:
                    if tag.name == "range":
                        rb_line.range = tag.attrs["value"]
                    if tag.name == "bearing":
                        rb_line.bearing = tag.attrs["value"]
                    # Sometimes ATAK sends NaN for the inclination which causes issues in the DB
                    if tag.name == "inclination" and tag.attrs["value"].isnumeric():
                        rb_line.inclination = tag.attrs["value"]
                    if tag.name == "anchorUID":
                        rb_line.anchor_uid = tag.attrs["value"]
                    if tag.name == "rangeUnits":
                        rb_line.range_units = tag.attrs["value"]
                    if tag.name == "bearingUnits":
                        rb_line.bearing_units = tag.attrs["value"]
                    if tag.name == "northRef":
                        rb_line.north_ref = tag.attrs["value"]
                    if tag.name == "color":
                        rb_line.color = tag.attrs["value"]
                        rb_line.color_hex = rb_line.color_to_hex()
                    if tag.name == "contact":
                        rb_line.callsign = tag.attrs["callsign"]
                    if tag.name == "strokeColor":
                        rb_line.stroke_color = tag.attrs["value"]
                    if tag.name == "strokeWeight":
                        rb_line.stroke_weight = tag.attrs["value"]
                    if tag.name == "labels_on":
                        rb_line.labels_on = tag.attrs["value"] == "true"

                with self.context:

                    start_point = self.db.session.execute(
                        self.db.session.query(Point).filter(Point.id == point_pk)
                    ).first()[0]
                    end_point = rb_line.calc_end_point(start_point)
                    rb_line.end_latitude = end_point["latitude"]
                    rb_line.end_longitude = end_point["longitude"]

                    try:
                        self.db.session.add(rb_line)
                        self.db.session.commit()
                        self.logger.debug("Inserted new R&B line: {}".format(rb_line.uid))
                    except exc.IntegrityError:
                        self.db.session.rollback()
                        self.db.session.execute(
                            update(RBLine)
                            .where(RBLine.uid == rb_line.uid)
                            .values(**rb_line.serialize())
                        )
                        self.db.session.commit()
                        self.logger.debug("Updated R&B line: {}".format(rb_line.uid))

                    rb_line.point = start_point
                    self.socketio.emit("rb_line", rb_line.to_json(), namespace="/socket.io")

    def parse_stats(self, event, uid):
        stats = event.find("stats")
        eud_stats = EUDStats()
        if stats:
            eud_stats.timestamp = datetime_from_iso8601_string(event.attrs.get("time"))
            eud_stats.eud_uid = uid
            eud_stats.battery_status = stats.attrs.get("battery_status")
            eud_stats.ip_address = stats.attrs.get("ip_address")
            if stats.attrs.get("app_framerate"):
                eud_stats.app_framerate = int(stats.attrs.get("app_framerate"))
            if stats.attrs.get("deviceDataRx"):
                eud_stats.deviceDataRx = int(stats.attrs.get("deviceDataRx"))
            if stats.attrs.get("deviceDataTx"):
                eud_stats.deviceDataTx = int(stats.attrs.get("deviceDataTx"))
            if stats.attrs.get("heap_current_size"):
                eud_stats.heap_current_size = int(stats.attrs.get("heap_current_size"))
            if stats.attrs.get("heap_free_size"):
                eud_stats.heap_free_size = int(stats.attrs.get("heap_free_size"))
            if stats.attrs.get("heap_max_size"):
                eud_stats.heap_max_size = int(stats.attrs.get("heap_max_size"))
            if stats.attrs.get("storage_available"):
                eud_stats.storage_available = int(stats.attrs.get("storage_available"))
            if stats.attrs.get("storage_total"):
                eud_stats.storage_total = int(stats.attrs.get("storage_total"))
            if stats.attrs.get("battery_temp"):
                eud_stats.battery_temp = int(stats.attrs.get("battery_temp"))
            if stats.attrs.get("battery"):
                eud_stats.battery = int(stats.attrs.get("battery").replace("%", ""))

            with self.context:
                self.db.session.add(eud_stats)
                self.db.session.commit()

    def publish_to_meshtastic(self, body):
        for channel in self.get_meshtastic_channels():
            body.channel_id = channel
            routing_key = "{}.2.e.{}.outgoing".format(
                self.context.app.config.get("OTS_MESHTASTIC_TOPIC"), channel
            )
            self.rabbit_channel.basic_publish(
                exchange="amq.topic",
                routing_key=routing_key,
                body=body.SerializeToString(),
                properties=pika.BasicProperties(
                    expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                ),
            )
            self.logger.debug("Published message to " + routing_key)

    def get_tak_v2_codec(self):
        if self.tak_v2_codec is None and not self.tak_v2_unavailable:
            try:
                self.tak_v2_codec = meshtastic_tak_v2.TakV2Codec()
            except meshtastic_tak_v2.TakV2Error as e:
                self.tak_v2_unavailable = True
                self.logger.error(f"Can't send map items to Meshtastic: {e}")
        return self.tak_v2_codec

    def flush_map_items_timer(self):
        try:
            self.flush_map_items()
        finally:
            self.rabbit_connection.call_later(15, self.flush_map_items_timer)

    def flush_map_items(self):
        """Send map items the throttle held back earlier, once it allows them."""
        for payload, from_id, uid, item_uid in self.map_item_throttle.due():
            try:
                self.send_map_item_to_meshtastic(payload, from_id, uid, item_uid)
            except BaseException as e:
                self.logger.error(f"Failed to send held back map item to Meshtastic: {e}")

    def send_map_item_to_meshtastic(self, payload: bytes, from_id: int, uid: str, item_uid: str):
        data = mesh_pb2.Data()
        data.portnum = portnums_pb2.ATAK_PLUGIN_V2
        data.payload = payload
        self.publish_to_meshtastic(self.get_protobuf(data, uid=uid, from_id=from_id))
        self.logger.debug(f"Sent {item_uid} to Meshtastic ({len(payload)} bytes)")

    def expire_deleted_items(self, event):
        """Mark stored CoT for a deleted item as stale.

        Deleting a marker in the web UI (or a t-x-d-d from a TAK client) removes it from TAK
        clients' maps, but its stored CoT would otherwise still be replayed to EUDs that
        reconnect (see EudHandler.replay_meshtastic_items).
        """
        uids = {event.attrs.get("uid")}
        uids.update(link.attrs.get("uid") for link in event.find_all("link"))
        uids.discard(None)
        uids.discard("")
        if not uids:
            return
        try:
            with self.context:
                self.db.session.execute(
                    update(CoT)
                    .where(CoT.uid.in_(uids), CoT.type != "t-x-d-d")
                    .values(stale=datetime.now(timezone.utc))
                )
                self.db.session.commit()
        except BaseException as e:
            self.logger.error(f"Failed to expire deleted items {uids}: {e}")
            self.logger.debug(traceback.format_exc())

    def has_own_radio(self, eud) -> bool:
        """True if this EUD's own radio sent its PLI over the mesh recently, so the EUD reaches
        the mesh by itself and OTS shouldn't send its traffic there too."""
        seconds = self.context.app.config.get("OTS_MESHTASTIC_OWN_RADIO_SECONDS", 1800)
        last = getattr(eud, "last_mesh_pli", None)
        if not seconds or not isinstance(last, datetime):
            return False
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last).total_seconds() < seconds

    def may_publish_to_meshtastic(self, user_id) -> bool:
        """False if the user's IN groups don't include the Meshtastic group. Users without IN
        groups use __ANON__ (see route_cot) and are allowed. Call inside the app context."""
        memberships = (
            self.db.session.execute(
                select(GroupUser).filter_by(user_id=user_id, direction=Group.IN, enabled=True)
            )
            .scalars()
            .all()
        )
        if not memberships:
            return True
        meshtastic_group = self.context.app.config.get("OTS_MESHTASTIC_GROUP")
        return any(m.group.name == meshtastic_group for m in memberships)

    def publish_map_item_to_meshtastic(
        self, cot: str, event, uid: str | None, user_id: int | None = None
    ):
        """Send a marker, shape, route, CASEVAC, emergency or task to the mesh as ATAK_PLUGIN_V2.

        Off unless OTS_MESHTASTIC_PUBLISH_MAP_ITEMS is enabled. Only broadcast items from TAK
        clients are sent: server generated CoT (ADS-B, AIS, the web UI) has no sender UID here,
        items from EUDs on the mesh are already there, and items addressed to particular users
        or to a Data Sync mission (any <dest>) would reach everyone on the mesh.
        """
        config = self.context.app.config
        if not config.get("OTS_ENABLE_MESHTASTIC") or not config.get(
            "OTS_MESHTASTIC_PUBLISH_MAP_ITEMS"
        ):
            return
        if not uid:
            return

        # PLI and GeoChat are already published to the mesh as legacy TAKPacket messages.
        # Skip them, pings, deletes and other protocol traffic before doing any parsing.
        # Tasks (t-s) are map items.
        cot_type = event.attrs.get("type", "")
        if event.find("takv") or cot_type.startswith(("b-t-f", "t-x-")):
            return
        if event.find("dest"):
            return

        try:
            with self.context:
                eud = self.db.session.execute(select(EUD).filter_by(uid=uid)).first()
                if not eud or eud[0].platform == "Meshtastic":
                    return
                if user_id and not self.may_publish_to_meshtastic(user_id):
                    return
                # A phone with its own radio on the mesh has already sent the item there
                if self.has_own_radio(eud[0]):
                    return
                from_id = eud[0].meshtastic_id

            codec = self.get_tak_v2_codec()
            if not codec:
                return

            try:
                encoded = codec.encode(cot)
            except meshtastic_tak_v2.TakV2Error as e:
                self.logger.warning(
                    f"Not sending {cot_type} {event.attrs.get('uid')} to Meshtastic: {e}"
                )
                return

            if encoded.variant not in meshtastic_tak_v2.MAP_ITEM_VARIANTS:
                return

            self.flush_map_items()
            item = (encoded.payload, from_id, uid, encoded.uid)
            if not self.map_item_throttle.offer(
                encoded.uid,
                encoded.content_digest,
                encoded.variant,
                encoded.stale_seconds,
                item,
            ):
                self.logger.debug(f"Holding back {encoded.uid}, it was sent to Meshtastic recently")
                return

            self.send_map_item_to_meshtastic(*item)
        except BaseException as e:
            self.logger.error(f"Failed to send map item to Meshtastic: {e}")
            self.logger.debug(traceback.format_exc())

    def get_meshtastic_channels(self):
        with self.context:
            channels = self.db.session.execute(self.db.session.query(MeshtasticChannel)).scalars()
            downlink_channels = []
            for channel in channels:
                if channel.downlink_enabled:
                    downlink_channels.append(channel.name)
            return downlink_channels

    def send_disconnect_cot(self, uid: str, user_id: str):
        self.logger.warning("Sending disconnect cot to {}".format(uid))
        if uid:
            now = datetime.now(timezone.utc)
            stale = datetime.now(timezone.utc) + timedelta(seconds=10)

            event = Element(
                "event",
                {
                    "how": "h-g-i-g-o",
                    "type": "t-x-d-d",
                    "version": "2.0",
                    "uid": str(uuid.uuid4()),
                    "start": iso8601_string_from_datetime(now),
                    "time": iso8601_string_from_datetime(now),
                    "stale": iso8601_string_from_datetime(stale),
                },
            )
            point = SubElement(
                event,
                "point",
                {"ce": "9999999", "le": "9999999", "hae": "0", "lat": "0", "lon": "0"},
            )
            detail = SubElement(event, "detail")
            link = SubElement(detail, "link", {"relation": "p-p", "uid": uid, "type": "a-f-G-U-C"})
            flow_tags = SubElement(
                detail,
                "_flow-tags_",
                {f"TAK-Server-{app.config.get('OTS_NODE_ID')}": iso8601_string_from_datetime(now)},
            )

            message = json.dumps({"uid": uid, "cot": tostring(event).decode("utf-8")})
            if self.rabbit_channel and not self.rabbit_channel.is_closed and user_id:
                with self.context:
                    group_query = db.session.query(GroupUser).filter_by(
                        user_id=user_id, direction=Group.OUT, enabled=True
                    )
                    groups = db.session.execute(group_query).all()
                    for group in groups:
                        group = group[0]
                        self.rabbit_channel.basic_publish(
                            exchange="groups",
                            routing_key=f"{group.group.name}.{group.direction}",
                            body=message,
                            properties=pika.BasicProperties(
                                expiration=app.config.get("OTS_RABBITMQ_TTL")
                            ),
                        )

                        self.rabbit_channel.queue_unbind(
                            queue=uid,
                            exchange="groups",
                            routing_key=f"{group.group.name}.{group.direction}",
                        )

                        self.logger.debug(
                            f"Unbound {uid} from {group.group.name}.{group.direction}"
                        )
            elif self.rabbit_channel and not self.rabbit_channel.is_closed:
                self.rabbit_channel.basic_publish(
                    exchange="groups",
                    routing_key=f"__ANON__.{Group.OUT}",
                    body=message,
                    properties=pika.BasicProperties(expiration=app.config.get("OTS_RABBITMQ_TTL")),
                )

                self.rabbit_channel.queue_unbind(
                    queue=uid, exchange="groups", routing_key=f"__ANON__.{Group.OUT}"
                )

            with self.context:
                missions = db.session.execute(db.session.query(Mission)).all()
                for mission in missions:
                    self.rabbit_channel.queue_unbind(
                        queue=uid,
                        exchange="missions",
                        routing_key=f"missions.{mission[0].name}",
                    )
                    self.logger.debug(f"Unbound {uid} from mission.{mission[0].name}")

                db.session.execute(
                    update(EUD)
                    .filter(EUD.uid == uid)
                    .values(last_status="Disconnected", last_event_time=now)
                )
                db.session.commit()

    def generate_mission_change(self, uid: str, event: BeautifulSoup):
        destinations = event.find_all("dest")
        mission_changes = []

        if not destinations:
            return

        for destination in destinations:
            if "mission" in destination.attrs:
                with self.context:
                    mission = db.session.execute(
                        db.session.query(Mission).filter_by(name=destination.attrs["mission"])
                    ).first()

                    if not mission:
                        self.logger.error(f"No such mission found: {destination.attrs['mission']}")
                        return

                    mission = mission[0]
                    self.rabbit_channel.basic_publish(
                        "missions",
                        routing_key=f"missions.{destination.attrs['mission']}",
                        body=json.dumps({"uid": uid, "cot": str(event)}),
                        properties=pika.BasicProperties(
                            expiration=app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )

                    mission_uid = db.session.execute(
                        db.session.query(MissionUID).filter_by(uid=event.attrs["uid"])
                    ).first()

                    if not mission_uid:
                        mission_uid = MissionUID()
                        mission_uid.uid = event.attrs["uid"]
                        mission_uid.mission_name = destination.attrs["mission"]
                        mission_uid.timestamp = datetime_from_iso8601_string(event.attrs["start"])
                        mission_uid.creator_uid = uid
                        mission_uid.cot_type = event.attrs["type"]

                        color = event.find("color")
                        icon = event.find("usericon")
                        point = event.find("point")
                        contact = event.find("contact")

                        if color and "argb" in color.attrs:
                            mission_uid.color = color.attrs["argb"]
                        elif color and "value" in color.attrs:
                            mission_uid.color = color.attrs["value"]
                        if icon:
                            mission_uid.iconset_path = icon["iconsetpath"]
                        if point:
                            mission_uid.latitude = float(point.attrs["lat"])
                            mission_uid.longitude = float(point.attrs["lon"])
                        if contact:
                            mission_uid.callsign = contact.attrs["callsign"]

                        try:
                            db.session.add(mission_uid)
                            db.session.commit()
                        except sqlalchemy.exc.IntegrityError:
                            db.session.rollback()
                            db.session.execute(update(MissionUID).values(**mission_uid.serialize()))

                        mission_change = MissionChange()
                        mission_change.isFederatedChange = False
                        mission_change.change_type = MissionChange.ADD_CONTENT
                        mission_change.mission_name = destination.attrs["mission"]
                        mission_change.timestamp = datetime_from_iso8601_string(
                            event.attrs["start"]
                        )
                        mission_change.creator_uid = uid
                        mission_change.server_time = datetime_from_iso8601_string(
                            event.attrs["start"]
                        )
                        mission_change.mission_uid = event.attrs["uid"]

                        change_pk = db.session.execute(
                            insert(MissionChange).values(**mission_change.serialize())
                        )
                        db.session.commit()

                        body = {
                            "uid": self.context.app.config.get("OTS_NODE_ID"),
                            "cot": tostring(
                                generate_mission_change_cot(
                                    mission_name=str(destination.attrs["mission"]),
                                    mission=mission,
                                    mission_change=mission_change,
                                    cot_event=event,
                                )
                            ).decode("utf-8"),
                        }
                        mission_changes.append({"mission": mission.name, "message": body})
                        self.rabbit_channel.basic_publish(
                            "missions",
                            routing_key=f"missions.{mission.name}",
                            body=json.dumps(body),
                        )

        if mission_changes:
            for change in mission_changes:
                self.rabbit_channel.basic_publish(
                    "missions",
                    routing_key=f"missions.{change['mission']}",
                    body=json.dumps(change["message"]),
                    properties=pika.BasicProperties(
                        expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                    ),
                )

    def route_cot(self, event, uid: str, user_id: int):
        if not uid or uid == self.context.app.config.get("OTS_NODE_ID"):
            # This is a server generated CoT (i.e. ADS-B scheduled job) which was already properly routed
            return

        destinations = event.find_all("dest")
        if destinations:

            for destination in destinations:
                # ATAK and WinTAK use callsign, iTAK uses uid
                if "callsign" in destination.attrs and destination.attrs["callsign"]:
                    self.rabbit_channel.basic_publish(
                        exchange="dms",
                        routing_key=destination.attrs["callsign"],
                        body=json.dumps({"uid": uid, "cot": str(event)}),
                        properties=pika.BasicProperties(
                            expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )

                # iTAK uses its own UID in the <dest> tag when sending CoTs to a mission so we don't send those to the dms exchange
                elif "uid" in destination.attrs and destination["uid"] != uid:
                    self.rabbit_channel.basic_publish(
                        exchange="dms",
                        routing_key=destination.attrs["uid"],
                        body=json.dumps({"uid": uid, "cot": str(event)}),
                        properties=pika.BasicProperties(
                            expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )

                # CoT messages belonging to Data Sync missions (i.e. <dest mission="mission name" /> are handled by cot_parser

        if not destinations and not user_id:
            # Publish all CoT messages received by TCP and that have no destination to the __ANON__ group
            self.rabbit_channel.basic_publish(
                exchange="groups",
                routing_key="__ANON__.OUT",
                body=json.dumps({"uid": uid, "cot": str(event)}),
                properties=pika.BasicProperties(expiration=app.config.get("OTS_RABBITMQ_TTL")),
            )
            return

        # TODO: LDAP
        if not destinations:
            with self.context:
                group_memberships = db.session.execute(
                    db.session.query(GroupUser).filter_by(
                        user_id=user_id, direction=Group.IN, enabled=True
                    )
                ).all()
                if not group_memberships:
                    # Default to the __ANON__ group if the user doesn't belong to any IN groups
                    self.rabbit_channel.basic_publish(
                        exchange="groups",
                        routing_key="__ANON__.OUT",
                        body=json.dumps({"uid": uid, "cot": str(event)}),
                        properties=pika.BasicProperties(
                            expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )

                for membership in group_memberships:
                    membership = membership[0]
                    self.rabbit_channel.basic_publish(
                        exchange="groups",
                        routing_key=f"{membership.group.name}.{Group.OUT}",
                        body=json.dumps({"uid": uid, "cot": str(event)}),
                        properties=pika.BasicProperties(
                            expiration=self.context.app.config.get("OTS_RABBITMQ_TTL")
                        ),
                    )

    def on_message(
        self,
        channel: pika.channel.Channel,
        basic_deliver: pika.spec.Basic.Deliver,
        properties: pika.spec.BasicProperties,
        body: bytes,
    ):
        try:
            start = time.time()
            body = json.loads(body)

            if body.get("disconnected"):
                self.send_disconnect_cot(body.get("uid"), body.get("user_id"))
                self.rabbit_channel.basic_ack(delivery_tag=basic_deliver.delivery_tag)
                return

            soup = BeautifulSoup(body["cot"], "xml")
            event: BeautifulSoup | None = soup.find("event")

            if not event:
                self.rabbit_channel.basic_ack(delivery_tag=basic_deliver.delivery_tag)
                return

            uid = body["uid"] or event.attrs["uid"]
            if uid == self.context.app.config["OTS_NODE_ID"]:
                uid = None

            # Set by the Meshtastic controller for ATAK_PLUGIN_V2 CoT it received from the mesh.
            # It has already routed that CoT to TAK clients and it must not be sent back to the mesh.
            from_meshtastic = bool(body.get("from_meshtastic"))

            if event:
                if event.attrs.get("type") == "t-x-d-d":
                    self.expire_deleted_items(event)
                cot_pk = self.insert_cot(soup, event, uid, from_meshtastic)
                point_pk = self.parse_point(event, uid, cot_pk, not from_meshtastic)
                self.parse_geochat(event, cot_pk, point_pk, not from_meshtastic)
                self.parse_video(event, cot_pk)
                self.parse_alert(event, uid, point_pk, cot_pk)
                self.parse_casevac(event, uid, point_pk, cot_pk)
                self.parse_marker(event, uid, point_pk, cot_pk)
                self.parse_rbline(event, uid, point_pk, cot_pk)
                self.parse_stats(event, uid)
                self.generate_mission_change(uid, event)
                if not from_meshtastic:
                    self.route_cot(event, uid, body.get("user_id"))
                    self.publish_map_item_to_meshtastic(
                        body["cot"], event, uid, body.get("user_id")
                    )
                self.rabbit_channel.basic_ack(delivery_tag=basic_deliver.delivery_tag)

                # EUD went offline
                if event.attrs["type"] == "t-x-d-d":

                    try:
                        with self.context:
                            eud = self.db.session.execute(
                                self.db.session.query(EUD).filter_by(uid=uid)
                            ).first()
                            if eud:
                                eud = eud[0]
                                eud.last_event_time = datetime_from_iso8601_string(
                                    event.attrs["start"]
                                )
                                eud.last_status = "Disconnected"
                                self.db.session.commit()
                                self.logger.debug("Updated {}".format(uid))
                                eud_json = eud.to_json()
                                # The first time an EUD connects but doesn't have a location.
                                # Tells the UI what kind of EUD this is, ie ATAK/WinTAK/iTAK or OpenTAK ICU
                                if not eud_json["last_point"]:
                                    eud_json["type"] = event.attrs["type"]
                                self.socketio.emit("eud", eud.to_json(), namespace="/socket.io")
                    except BaseException as e:
                        self.logger.error("Failed to update EUD: {}".format(e))
                        self.logger.debug(traceback.format_exc())

        except BaseException as e:
            self.logger.error(f"Failed to parse CoT: {e}")
            self.logger.debug(traceback.format_exc())
            self.rabbit_channel.basic_nack(delivery_tag=basic_deliver.delivery_tag, requeue=False)


def setup_logging(app):
    level = logging.INFO
    if app.config.get("DEBUG"):
        level = logging.DEBUG
    logger.setLevel(level)

    if sys.stdout.isatty():
        color_log_handler = colorlog.StreamHandler()
        color_log_formatter = colorlog.ColoredFormatter(
            "%(log_color)s[%(asctime)s] - cot_parser[%(process)d] - %(module)s - %(funcName)s - %(lineno)d - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S %Z",
        )
        color_log_handler.setFormatter(color_log_formatter)
        logger.addHandler(color_log_handler)
        logger.info("Added color logger")

    os.makedirs(os.path.join(app.config.get("OTS_DATA_FOLDER"), "logs"), exist_ok=True)
    fh = TimedRotatingFileHandler(
        os.path.join(app.config.get("OTS_DATA_FOLDER"), "logs", "cot_parser.log"),
        when=app.config.get("OTS_LOG_ROTATE_WHEN"),
        interval=app.config.get("OTS_LOG_ROTATE_INTERVAL"),
        backupCount=app.config.get("OTS_BACKUP_COUNT"),
    )
    fh.setFormatter(
        logging.Formatter(
            "[%(asctime)s] - cot_parser[%(process)d] - %(module)s - %(funcName)s - %(lineno)d - %(levelname)s - %(message)s"
        )
    )
    logger.addHandler(fh)


def create_app():
    app = Flask(__name__)
    app.config.from_object(DefaultConfig)

    # Load config.yml if it exists
    if os.path.exists(os.path.join(app.config.get("OTS_DATA_FOLDER"), "config.yml")):
        app.config.from_file(
            os.path.join(app.config.get("OTS_DATA_FOLDER"), "config.yml"), load=yaml.safe_load
        )
    else:
        # First run, created config.yml based on default settings
        logger.info("Creating config.yml")
        with open(os.path.join(app.config.get("OTS_DATA_FOLDER"), "config.yml"), "w") as config:
            conf = {}
            for option in DefaultConfig.__dict__:
                # Fix the sqlite DB path on Windows
                if (
                    option == "SQLALCHEMY_DATABASE_URI"
                    and platform.system() == "Windows"
                    and DefaultConfig.__dict__[option].startswith("sqlite")
                ):
                    conf[option] = (
                        DefaultConfig.__dict__[option].replace("////", "///").replace("\\", "/")
                    )
                elif option.isupper():
                    conf[option] = DefaultConfig.__dict__[option]
            config.write(yaml.safe_dump(conf))

    setup_logging(app)
    db.init_app(app)

    try:
        fsqla.FsModels.set_db_info(db)
    except sqlalchemy.exc.InvalidRequestError:
        pass

    from opentakserver.models.role import Role
    from opentakserver.models.user import User

    user_datastore = SQLAlchemyUserDatastore(db, User, Role, WebAuthn)

    return app


app = create_app()
child_processes = []


@app.route("/status")
def status():
    return jsonify({"status": "ok"})


def main():
    sio = SocketIO(message_queue="amqp://" + app.config.get("OTS_RABBITMQ_SERVER_ADDRESS"))

    processes = 0
    while processes < app.config.get("OTS_COT_PARSER_PROCESSES"):
        try:
            pid = os.fork()
            if pid == 0:
                cot_parser = CoTController(app.app_context(), logger, db, sio)
                cot_parser.run()
            else:
                child_processes.append(pid)
        except KeyboardInterrupt:
            pass
        except BaseException as e:
            logger.error(f"cot_parser error: {e}")
            logger.debug(traceback.format_exc())
        processes += 1

    for i, child in enumerate(child_processes):
        try:
            os.waitpid(child, 0)
        except BaseException:
            logger.info(f"Exiting...")
            sys.exit()


if __name__ == "__main__":
    main()
