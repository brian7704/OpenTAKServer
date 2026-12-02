import asyncio
from uuid import uuid4

from sqlalchemy import delete, select

from opentakserver.extensions import db
from opentakserver.fed_client import fed_daemon
from opentakserver.models.Federate import Federate
from opentakserver.models.FederateGroupMapping import FederateGroupMapping
from opentakserver.models.FederateGroups import FederateGroups
from opentakserver.models.FederationConnection import FederationConnection
from opentakserver.models.Group import Group
from opentakserver.proto import fig_pb2


def test_refresh_preserves_mappings_and_routes_incoming_cot_by_federate(app, monkeypatch):
    with app.app_context():
        federate = Federate(
            name="group-sync-test",
            certificate_file="test-only",
            issuer="test-only",
            subject="test-only",
            serial_number=uuid4().hex,
            federate_group_mapping=True,
            automatic_group_mapping=False,
        )
        db.session.add(federate)
        db.session.flush()
        federate_id = federate.id
        connection_id = -federate_id
        connection = FederationConnection(
            id=connection_id,
            display_name="group-sync-test",
            address="localhost",
            port=9001,
            enabled=False,
            unlimited_retries=False,
            use_token_auth=False,
            federate_id=federate_id,
        )
        db.session.add(connection)
        local_group = db.session.scalar(select(Group).filter_by(name="__ANON__"))
        daemon = fed_daemon.FedDaemon.__new__(fed_daemon.FedDaemon)
        daemon.db = db
        daemon.app = app
        daemon.fed_connection = connection
        daemon.streams = []
        daemon.rabbitmq_channel = object()
        daemon.healthy_since = None
        daemon.update_connection_status = lambda _connected, _error: None

        def groups():
            return {
                group.group_name: group
                for group in db.session.scalars(
                    select(FederateGroups).filter_by(federation_id=federate_id)
                )
            }

        def update(names):
            daemon.sync_federate_groups(fig_pb2.FederateGroups(federateGroups=names))

        try:
            update(["kept", "removed"])
            initial = groups()
            kept_id = initial["kept"].id
            for group in initial.values():
                db.session.add(
                    FederateGroupMapping(
                        federate_group_id=group.id,
                        group_id=local_group.id,
                        federation_id=federate_id,
                    )
                )
            db.session.commit()

            status = fig_pb2.FederateGroups()
            status.streamUpdate.status = fig_pb2.ServerHealth.SERVING
            daemon.sync_federate_groups(status)
            assert set(groups()) == {"kept", "removed"}
            update(["kept", "new", "new"])
            update(["new", "kept"])

            refreshed = groups()
            assert set(refreshed) == {"kept", "new"}
            assert refreshed["kept"].id == kept_id
            assert db.session.scalars(
                select(FederateGroupMapping.federate_group_id).filter_by(federation_id=federate_id)
            ).all() == [kept_id]

            class Peer:
                async def ClientEventStream(self, subscription):
                    event = fig_pb2.FederatedEvent(federateGroups=["kept"])
                    event.event.uid = "group-sync-event"
                    yield event
                    raise asyncio.CancelledError

            published = []
            monkeypatch.setattr(fed_daemon, "federated_event2cot", lambda _event: "<event/>")
            monkeypatch.setattr(daemon, "publish_cot", lambda *args: published.append(args))
            asyncio.run(daemon.client_event_stream(Peer(), fig_pb2.Subscription()))
            assert published == [("__ANON__", "<event/>", "group-sync-event")]

            update([])
            assert not groups()
        finally:
            db.session.rollback()
            db.session.execute(delete(FederateGroupMapping).filter_by(federation_id=federate_id))
            db.session.execute(delete(FederateGroups).filter_by(federation_id=federate_id))
            db.session.execute(delete(FederationConnection).filter_by(id=connection_id))
            db.session.execute(delete(Federate).filter_by(id=federate_id))
            db.session.commit()
