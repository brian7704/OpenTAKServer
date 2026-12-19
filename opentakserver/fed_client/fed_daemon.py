import argparse
import asyncio
import functools
import json
import logging
import os
import signal
import sys
import traceback
import uuid
from gettext import gettext
from logging.handlers import TimedRotatingFileHandler
from time import monotonic

import colorlog
import grpc
import pika
import sqlalchemy
import yaml
from flask import Flask
from flask_login import current_user
from flask_security import SQLAlchemyUserDatastore
from flask_security.models import fsqla
from sqlalchemy import select, update, delete, insert
from collections.abc import AsyncIterable

import opentakserver
from opentakserver.fed_client.groups import outgoing_federate_groups
from opentakserver.fed_client.RabbitMQAsyncClient import RabbitMQAsyncClient
from opentakserver.fed_client.data_converter import federated_event2cot, cot2federated_event
from opentakserver.models.Group import Group
from opentakserver.models.GroupUser import GroupUser
from opentakserver.models.WebAuthn import WebAuthn

from opentakserver.defaultconfig import DefaultConfig

from opentakserver.proto import fig_pb2_grpc, fig_pb2
from opentakserver.proto.fig_pb2 import FederatedEvent
from pika.channel import Channel
from pika.spec import Basic, BasicProperties

from opentakserver.models.FederationConnection import FederationConnection
from opentakserver.models.Federate import Federate
from opentakserver.models.CoT import CoT
from opentakserver.models.CasEvac import CasEvac
from opentakserver.models.ZMIST import ZMIST
from opentakserver.models.Chatrooms import Chatroom
from opentakserver.models.ChatroomsUids import ChatroomsUids
from opentakserver.models.DataPackage import DataPackage
from opentakserver.models.Certificate import Certificate
from opentakserver.models.EUDStats import EUDStats
from opentakserver.models.DeviceProfiles import DeviceProfiles
from opentakserver.models.VideoStream import VideoStream
from opentakserver.models.VideoRecording import VideoRecording
from opentakserver.models.RBLine import RBLine
from opentakserver.models.Point import Point
from opentakserver.models.Marker import Marker
from opentakserver.models.EUD import EUD
from opentakserver.models.Alert import Alert
from opentakserver.models.Federate import Federate
from opentakserver.models.Mission import Mission
from opentakserver.models.MissionLogEntry import MissionLogEntry
from opentakserver.models.MissionContentMission import MissionContentMission
from opentakserver.models.MissionChange import MissionChange
from opentakserver.models.MissionInvitation import MissionInvitation
from opentakserver.models.GroupMission import GroupMission
from opentakserver.models.FederationGroups import FederationGroups
from opentakserver.models.CITrap import CITrap
from opentakserver.rabbitmq_client import RabbitMQClient
from opentakserver.models.FederateGroups import FederateGroups
from opentakserver.models.FederateGroupMapping import FederateGroupMapping
from opentakserver.extensions import db, logger, ldap_manager


class FedDaemon(RabbitMQAsyncClient):
    def __init__(self, connection_id: int):
        signal.signal(signal.SIGINT, self.sig_handler)
        self.shutdown = False
        self.connection = None
        self.federated_groups = []
        self.receive_queue = asyncio.Queue()
        self.server_rol_queue = asyncio.Queue()
        self.client_groups_queue = asyncio.Queue()
        self.send_queue = asyncio.Queue()
        self.background_tasks = set()
        self.client_event_stream_connected = False
        self.server_event_stream_connected = False
        self.queue_bound = False
        self.fed_connection: FederationConnection | None = None
        self.enabled = False
        self.connected = False
        self.rabbitmq_channel: pika.channel.Channel | None = None
        self.streams = []
        self.app = None
        self.stub = None
        self.grpc_channel = None

        self.create_app()

        self.db = db
        # user_id -> (expiry timestamp, names of the groups the user writes to)
        self.sender_groups_cache: dict[int, tuple[float, set[str]]] = {}

        logger.debug("Initializing federation connection")

        with self.app.app_context():
            query = select(FederationConnection).filter_by(id=connection_id)
            connection = self.db.session.execute(query).scalar()
            self.fed_connection = connection

            if not self.fed_connection.enabled:
                logger.warning(
                    f"Federation connection {self.fed_connection.display_name} is disabled"
                )
                return
            else:
                self.enabled = True

            self.local_groups = self.get_federated_groups()

            self.channel_creds = grpc.ssl_channel_credentials(
                open(
                    os.path.join(
                        self.app.config.get("OTS_DATA_FOLDER"),
                        "federation",
                        f"{self.fed_connection.federate.serial_number}.pem",
                    ),
                    "rb",
                ).read(),
                open(
                    os.path.join(
                        self.app.config.get("OTS_CA_FOLDER"),
                        "certs",
                        "opentakserver",
                        "opentakserver.nopass.key",
                    ),
                    "rb",
                ).read(),
                open(
                    os.path.join(
                        self.app.config.get("OTS_CA_FOLDER"),
                        "certs",
                        "opentakserver",
                        "opentakserver.pem",
                    ),
                    "rb",
                ).read(),
            )

        super().__init__(self.app.app_context())
        asyncio.run(self.federation_connect())

        self.bind_queue()

    def stop(self, error: str | None):
        self.shutdown = True
        self.update_connection_status(False, error)
        super().stop(error)
        logger.warning(
            f"Federation connection {self.fed_connection.display_name} is shutting down..."
        )
        for stream in self.streams:
            stream.cancel()

        for task in self.background_tasks:
            task.cancel()

        asyncio.get_event_loop().call_soon(self.grpc_channel.close)

    def update_connection_status(self, connected: bool, error: str | None):
        self.fed_connection.connected = connected
        if error:
            self.fed_connection.last_error = error
        elif connected and not error:
            self.fed_connection.last_error = None

        with self.app.app_context():
            self.db.session.execute(
                update(FederationConnection)
                .filter_by(id=self.fed_connection.id)
                .values(**self.fed_connection.serialize())
            )
            self.db.session.commit()

        if self.rabbitmq_channel is not None and self.rabbitmq_channel.is_open:
            message = {
                "method": "emit",
                "event": "federation",
                "data": self.fed_connection.to_json(),
                "namespace": "/socket.io",
                "room": None,
                "skip_sid": [],
                "callback": None,
                "binary": False,
                "host_id": uuid.uuid4().hex,
            }
            self.rabbitmq_channel.basic_publish(
                "flask-socketio",
                "",
                json.dumps(message),
                properties=pika.BasicProperties(expiration=self.app.config.get("OTS_RABBITMQ_TTL")),
            )

    def sig_handler(self, sig, frame):
        logger.warning(f"Caught CTRL+C, shutting down...")
        self.stop(None)

    def generate_subscription(self):
        identity = fig_pb2.Identity()
        identity.name = self.fed_connection.display_name
        identity.uid = self.app.config.get("OTS_NODE_ID")
        identity.description = str(self.fed_connection.description)
        identity.type = fig_pb2.Identity.FEDERATION_TAK_CLIENT
        identity.serverId = self.app.config.get("OTS_NODE_ID")

        subscription = fig_pb2.Subscription()
        subscription.identity.CopyFrom(identity)

        return subscription

    async def federation_connect(self):
        asyncio.get_event_loop().add_signal_handler(
            signal.SIGINT, functools.partial(self.sig_handler, sig=signal.SIGINT, frame=None)
        )

        await self.connect()

        async with grpc.aio.secure_channel(
            f"{self.fed_connection.address}:{self.fed_connection.port}",
            self.channel_creds,
            options=(("grpc.ssl_target_name_override", self.fed_connection.federate.common_name),),
            compression=grpc.Compression.Gzip,
        ) as channel:
            self.stub = fig_pb2_grpc.FederatedChannelStub(channel)
            self.grpc_channel = channel
            subscription = self.generate_subscription()

            async with asyncio.TaskGroup() as tg:
                task = tg.create_task(self.server_fed_groups_stream(self.stub, subscription))
                self.background_tasks.add(task)
                task.add_done_callback(self.background_tasks.discard)

                client_task = tg.create_task(self.client_event_stream(self.stub, subscription))
                self.background_tasks.add(client_task)
                client_task.add_done_callback(self.background_tasks.discard)

                server_rol_task = tg.create_task(self.server_rol(self.stub))
                self.background_tasks.add(server_rol_task)
                server_rol_task.add_done_callback(self.background_tasks.discard)

                client_fed_group = tg.create_task(self.client_fed_group_stream(self.stub))
                self.background_tasks.add(client_fed_group)
                client_fed_group.add_done_callback(self.background_tasks.discard)

                if self.app.config.get("OTS_FEDERATION_HEALTHCHECK", True):
                    health_task = tg.create_task(self.check_health(self.stub))
                    self.background_tasks.add(health_task)
                    health_task.add_done_callback(self.background_tasks.discard)

                self.connected = (
                    self.grpc_channel.get_state() == grpc.ChannelConnectivity.READY
                    or self.grpc_channel.get_state() == grpc.ChannelConnectivity.CONNECTING
                ) and self.queue_bound
                self.update_connection_status(self.connected, None)

    async def server_fed_groups_stream(self, stub, subscription):
        server_fed_groups = stub.ServerFederateGroupsStream(subscription)
        self.streams.append(server_fed_groups)

        try:
            with self.app.app_context():
                async for group in server_fed_groups:
                    logger.debug(group)
                    delete_query = delete(FederateGroupMapping).where(
                        FederateGroupMapping.federation_id == self.fed_connection.federate_id
                    )

                    self.db.session.execute(delete_query)

                    self.db.session.execute(
                        delete(FederateGroups).where(
                            FederateGroups.federation_id == self.fed_connection.federate_id
                        )
                    )

                    self.db.session.commit()

                    for federated_group_name in group.federateGroups:
                        federated_group = FederateGroups()
                        federated_group.federation_id = self.fed_connection.federate_id
                        federated_group.group_name = federated_group_name
                        self.db.session.add(federated_group)

                    self.db.session.commit()

        except asyncio.CancelledError:
            logger.debug("Server group stream is cancelled")
        except BaseException as e:
            logger.error(f"Server Group Stream Error: {e}")
            logger.debug(traceback.format_exc())
            await asyncio.sleep(self.fed_connection.reconnect_interval)
            # await self.client_event_stream(stub, subscription)

    async def client_event_stream(self, stub, subscription):
        ts_version = fig_pb2.TakServerVersion()
        ts_version.major = opentakserver.__version_tuple__[0]
        ts_version.minor = opentakserver.__version_tuple__[1]
        ts_version.patch = opentakserver.__version_tuple__[2]
        branch = ""
        for b in opentakserver.__version_tuple__[3:]:
            branch = branch + " " + str(b)
        ts_version.branch = branch.strip()
        ts_version.variant = "OpenTAKServer"

        subscription.version.CopyFrom(ts_version)

        logger.debug(subscription)

        client_stream = stub.ClientEventStream(subscription)
        self.streams.append(client_stream)
        self.client_event_stream_connected = True

        try:
            async for federated_event in client_stream:
                logger.debug(federated_event)
                if (
                    federated_event.HasField("federateHops")
                    and self.fed_connection.federate.max_hops > 0
                    and federated_event.federateHops.currentHops
                    > self.fed_connection.federate.max_hops
                ):
                    continue

                if not federated_event.HasField("event"):
                    continue

                if not self.rabbitmq_channel:
                    continue

                string_event = federated_event2cot(federated_event)
                if not string_event:
                    continue

                if self.fed_connection.federate.federate_group_mapping:
                    with self.app.app_context():
                        group_mappings = db.session.execute(
                            db.session.query(FederateGroupMapping).filter_by(
                                federation_id=self.fed_connection.id
                            )
                        ).all()
                        for fed_group in federated_event.federateGroups:
                            for mapping in group_mappings:
                                mapping = mapping[0]
                                if fed_group == mapping.federate_group.group_name:
                                    self.publish_cot(
                                        mapping.group.name, string_event, federated_event.event.uid
                                    )

                if (
                    self.fed_connection.federate.automatic_group_mapping
                    or self.fed_connection.federate.fallback_group_mapping
                ):
                    for fed_group in federated_event.federateGroups:
                        for local_group in self.local_groups:
                            if fed_group == local_group:

                                if string_event:
                                    self.publish_cot(
                                        local_group, string_event, federated_event.event.uid
                                    )

        except asyncio.CancelledError:
            logger.debug("Client event stream is cancelled")
        except BaseException as e:
            logger.error(f"Client Event Stream Error: {e}")
            logger.debug(traceback.format_exc())
            await asyncio.sleep(self.fed_connection.reconnect_interval)
            await self.client_event_stream(stub, subscription)

    def publish_cot(self, local_group: str, cot: str, uid: str):
        self.rabbitmq_channel.basic_publish(
            exchange="groups",
            routing_key=f"{local_group}.OUT",
            body=json.dumps(
                {
                    "cot": cot,
                    "uid": uid,
                }
            ),
            properties=pika.BasicProperties(expiration=self.app.config.get("OTS_RABBITMQ_TTL")),
        )

        self.rabbitmq_channel.basic_publish(
            exchange="firehose",
            body=json.dumps({"uid": uid, "cot": cot}),
            routing_key="",
            properties=pika.BasicProperties(expiration=self.app.config.get("OTS_RABBITMQ_TTL")),
        )

    async def server_rol(self, stub):
        server_rol = stub.ServerROLStream(self.server_rol_queue)

    async def client_fed_group_stream(self, stub):
        fed_groups = fig_pb2.FederateGroups()
        nested_groups = fig_pb2.FederateGroups()

        self.local_groups = self.get_federated_groups()

        if not len(self.local_groups):
            fed_groups.federateGroups.append("__ANON__")
            nested_groups.federateGroups.append("__ANON__")
        else:
            for local_group in self.local_groups:
                fed_groups.federateGroups.append(local_group)
                nested_groups.federateGroups.append(local_group)

        fed_hops = fig_pb2.FederateHops()
        fed_hops.maxHops = self.fed_connection.federate.max_hops
        fed_hops.currentHops = 1
        nested_groups.federateHops.CopyFrom(fed_hops)

        fed_provenance = fig_pb2.FederateProvenance()
        fed_provenance.federationServerId = self.app.config.get("OTS_NODE_ID")
        fed_provenance.federationServerName = self.app.config.get("OTS_NODE_ID")
        nested_groups.federateProvenance.append(fed_provenance)

        server_health = fig_pb2.ServerHealth()
        server_health.status = fig_pb2.ServerHealth.SERVING
        fed_groups.streamUpdate.CopyFrom(server_health)

        nested_groups.federateGroupHopLimits.CopyFrom(fig_pb2.FederateGroupHopLimits())

        fed_groups.nestedGroups.append(nested_groups)

        self.client_groups_queue.put_nowait(fed_groups)

        async def request_iterator():
            group = self.client_groups_queue.get_nowait()
            yield group

        groups = request_iterator()

        try:
            sub = await stub.ClientFederateGroupsStream(groups)
            logger.debug(f"{sub}")
        except asyncio.exceptions.CancelledError:
            # Don't show errors when the connection is manually shut down
            pass
        except BaseException as e:
            logger.error(f"Failed to establish client group stream: {e}")
            logger.debug(traceback.format_exc())
            self.stop(str(e))

    async def server_event_stream(self, stub, federated_event):
        self.send_queue.put_nowait(federated_event)

        async def request_iterator():
            message = self.send_queue.get_nowait()
            yield message

        messages = request_iterator()

        server_event = await stub.ServerEventStream(messages)
        logger.debug(f"server_response {server_event}")
        self.server_event_stream_connected = True

    async def check_health(self, stub):
        client_health = fig_pb2.ClientHealth()
        client_health.status = fig_pb2.ClientHealth.ServingStatus.SERVING

        while not self.shutdown:
            # Do not remove this line. For whatever magic asyncio reason that I hope to understand one day,
            # this loop doesn't work if `await asyncio.sleep(5)` is the first line in the loop.
            logger.debug("Pinging federate server")
            await asyncio.sleep(self.app.config.get("OTS_FEDERATION_HEALTHCHECK_INTERVAL", 5))
            health = await stub.HealthCheck(client_health)
            logger.debug(f"Server health is {health}")

    async def send_event(self, event):
        await self.stub.SendOneEvent(event)

    def event_deserializer(self, data: bytes):
        logger.warn(f"Got some bytes: {data.hex()}")

    def on_channel_open(self, channel):
        self.rabbitmq_channel = channel
        self.rabbitmq_channel.exchange_declare("federation", durable=True, exchange_type="fanout")
        self.bind_queue()

    def bind_queue(self):
        if (
            self.fed_connection is not None
            and self.rabbitmq_channel is not None
            and not self.queue_bound
        ):
            logger.debug(f"binding queue {self.fed_connection.display_name}")
            self.rabbitmq_channel.queue_declare(queue=self.fed_connection.display_name)
            self.rabbitmq_channel.queue_bind(
                queue=self.fed_connection.display_name,
                exchange="federation",
                routing_key=f"{self.fed_connection.display_name}.#",
            )
            self.rabbitmq_channel.queue_bind(
                queue=self.fed_connection.display_name,
                exchange="federation",
                routing_key="outgoing_messages",
            )
            self.rabbitmq_channel.basic_consume(
                queue=self.fed_connection.display_name,
                on_message_callback=self.on_message,
                auto_ack=True,
            )
            self.queue_bound = True
            self._consuming = True
            self.connected = (
                self.grpc_channel.get_state() == grpc.ChannelConnectivity.READY
                or self.grpc_channel.get_state() == grpc.ChannelConnectivity.CONNECTING
            ) and self.queue_bound

            self.update_connection_status(self.connected, None)

    def on_message(
        self,
        unused_channel: Channel,
        basic_deliver: Basic.Deliver,
        properties: BasicProperties,
        body,
    ):
        if basic_deliver.routing_key == "outgoing_messages" and self.stub:
            body = json.loads(body)
            federated_event = cot2federated_event(
                body.get("cot"), self.app.config.get("OTS_NODE_ID")
            )

            logger.warning(f"Got a message {body}")

            if not federated_event:
                return

            federate_groups = self.get_outgoing_federate_groups(body.get("user_id"))
            if federate_groups is None:
                logger.debug(
                    f"Not federating {body.get('uid')}, the sender isn't in any group of "
                    f"{self.fed_connection.display_name}"
                )
                return

            for group in federate_groups:
                federated_event.federateGroups.append(group)

            federate_provenance = fig_pb2.FederateProvenance()
            federate_provenance.federationServerId = self.app.config.get("OTS_NODE_ID")
            federated_event.federateProvenance.append(federate_provenance)

            federated_event.federateHops.maxHops = self.fed_connection.federate.max_hops
            federated_event.federateHops.currentHops = 1

            federated_event.federateGroupHopLimits.CopyFrom(fig_pb2.FederateGroupHopLimits())

            server_event_stream = asyncio.create_task(
                self.server_event_stream(self.stub, federated_event)
            )
            self.background_tasks.add(server_event_stream)
            server_event_stream.add_done_callback(self.background_tasks.discard)

            return

        try:
            federation_connection_name, topic = basic_deliver.routing_key.split(".")
        except IndexError:
            self.logger.error(f"Failed to parse topic: {basic_deliver.routing_key}")
            return

        if federation_connection_name == self.fed_connection.display_name and topic == "disable":
            if self._consuming and self.stub:
                self.fed_connection.enabled = False
                self.stop(None)
        elif federation_connection_name == self.fed_connection.display_name and topic == "groups":
            if self.stub:
                client_fed_group = asyncio.create_task(self.client_fed_group_stream(self.stub))
                self.background_tasks.add(client_fed_group)
                client_fed_group.add_done_callback(self.background_tasks.discard)

    def get_federated_groups(self):
        groups = []

        with self.app.app_context():
            federated_groups = self.db.session.execute(
                self.db.session.query(FederationGroups).filter_by(
                    federation_id=self.fed_connection.id, direction="OUT"
                )
            ).scalars()

            for group in federated_groups:
                groups.append(group.group.name)

        return groups

    def get_outgoing_federate_groups(self, user_id: int | None) -> list[str] | None:
        """
        Returns the groups to label an outgoing event with, or None to not federate the event.
        Only events from users who write (IN membership) to at least one of the connection's OUT
        groups are federated, the same membership cot_parser uses to route the event locally.
        """
        if not self.local_groups:
            return []

        if self.app.config.get("OTS_ENABLE_LDAP"):
            # LDAP group memberships aren't stored in the groups_users table
            return list(self.local_groups)

        return outgoing_federate_groups(self.local_groups, self.get_sender_groups(user_id))

    def get_sender_groups(self, user_id: int | None) -> set[str]:
        if user_id is None:
            return set()

        cached = self.sender_groups_cache.get(user_id)
        if cached and cached[0] > monotonic():
            return cached[1]

        with self.app.app_context():
            memberships = self.db.session.execute(
                self.db.session.query(GroupUser).filter_by(
                    user_id=user_id, direction=Group.IN, enabled=True
                )
            ).scalars()
            groups = {membership.group.name for membership in memberships}

        self.sender_groups_cache[user_id] = (monotonic() + 30, groups)
        return groups

    def get_all_groups(self) -> list:
        if self.app.config.get("OTS_ENABLE_LDAP"):
            groups = ldap_manager.get_user_groups(self.app.config.get("LDAP_BIND_USER_DN"))
            for group in groups:
                if group["cn"].lower().startswith(
                    self.app.config.get("OTS_LDAP_GROUP_PREFIX").lower()
                ) and not (
                    group["cn"].lower().endswith("_read") or group["cn"].lower().endswith("_write")
                ):

                    g = Group()
                    g.id = group["entryuuid"]
                    g.name = group["cn"]
                    g.distinguishedName = group["dn"]
                    g.type = Group.LDAP

                    groups.append(g.to_json())
        else:
            if not current_user.has_role("administrator"):
                groups = self.db.session.execute(
                    self.db.session.query(GroupUser).filter_by(user_id=current_user.id)
                ).scalars()
                # Make sure a group is only added once, not twice for both IN and OUT
                group_names = []
                for group in groups:
                    if group.group.name not in group_names:
                        group_names.append(group.group.name)
                    else:
                        continue
                    groups.append(group.group.to_json())

            else:
                groups = self.db.session.execute(self.db.session.query(Group)).scalars()
                for group in groups:
                    groups.append(group.to_json())

        return groups

    def setup_logging(self):
        level = logging.INFO
        if self.app.config.get("DEBUG"):
            level = logging.DEBUG
        logger.setLevel(level)

        if sys.stdout.isatty():
            color_log_handler = colorlog.StreamHandler()
            color_log_formatter = colorlog.ColoredFormatter(
                "%(log_color)s[%(asctime)s] - fed_client[%(process)d] - %(module)s - %(funcName)s - %(lineno)d - %(levelname)s - %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S %Z",
            )
            color_log_handler.setFormatter(color_log_formatter)
            logger.addHandler(color_log_handler)
            logger.info("Added color logger")

        os.makedirs(os.path.join(self.app.config.get("OTS_DATA_FOLDER"), "logs"), exist_ok=True)
        fh = TimedRotatingFileHandler(
            os.path.join(self.app.config.get("OTS_DATA_FOLDER"), "logs", "fed_client.log"),
            when=self.app.config.get("OTS_LOG_ROTATE_WHEN"),
            interval=self.app.config.get("OTS_LOG_ROTATE_INTERVAL"),
            backupCount=self.app.config.get("OTS_BACKUP_COUNT"),
        )
        fh.setFormatter(
            logging.Formatter(
                "[%(asctime)s] - fed_client[%(process)d] - %(module)s - %(funcName)s - %(lineno)d - %(levelname)s - %(message)s"
            )
        )
        logger.addHandler(fh)

    def create_app(self):
        self.app = Flask(__name__)
        self.app.config.from_object(DefaultConfig)

        # Load config.yml if it exists
        if os.path.exists(os.path.join(self.app.config.get("OTS_DATA_FOLDER"), "config.yml")):
            self.app.config.from_file(
                os.path.join(self.app.config.get("OTS_DATA_FOLDER"), "config.yml"),
                load=yaml.safe_load,
            )
        else:
            # First run, created config.yml based on default settings
            logger.info("Creating config.yml")
            with open(
                os.path.join(self.app.config.get("OTS_DATA_FOLDER"), "config.yml"), "w"
            ) as config:
                conf = {}
                for option in DefaultConfig.__dict__:
                    if option.isupper():
                        conf[option] = DefaultConfig.__dict__[option]
                config.write(yaml.safe_dump(conf))

        self.setup_logging()
        db.init_app(self.app)

        try:
            fsqla.FsModels.set_db_info(db)
        except sqlalchemy.exc.InvalidRequestError:
            pass

        from opentakserver.models.role import Role
        from opentakserver.models.user import User

        user_datastore = SQLAlchemyUserDatastore(db, User, Role, WebAuthn)


def args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--connection-id", type=int, default=None, required=True)
    return parser.parse_args()


def main():
    options = args()
    FedDaemon(options.connection_id)


if __name__ == "__main__":
    main()
