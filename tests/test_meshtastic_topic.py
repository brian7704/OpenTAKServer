import base64
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from meshtastic import BROADCAST_NUM, mesh_pb2, mqtt_pb2, portnums_pb2

from opentakserver.controllers.meshtastic_controller import MeshtasticController

PSK = base64.b64encode(bytes(range(32))).decode()


def url_safe_psk():
    # Bytes chosen so the standard Base64 form contains "+" and "/", which the URL-safe alphabet
    # replaces with "-" and "_". The Meshtastic app and CLI export channel PSKs in this form.
    return bytes([251, 255, 254] + list(range(29)))


def encrypted_envelope(key=None):
    data = mesh_pb2.Data(
        portnum=portnums_pb2.PortNum.POSITION_APP,
        payload=mesh_pb2.Position(latitude_i=1, longitude_i=2).SerializeToString(),
    )
    packet = mesh_pb2.MeshPacket(to=BROADCAST_NUM, id=1234)
    setattr(packet, "from", 0x0811A88C)
    nonce = packet.id.to_bytes(8, "little") + getattr(packet, "from").to_bytes(8, "little")
    encryptor = Cipher(algorithms.AES(key or base64.b64decode(PSK)), modes.CTR(nonce)).encryptor()
    packet.encrypted = encryptor.update(data.SerializeToString()) + encryptor.finalize()
    return mqtt_pb2.ServiceEnvelope(packet=packet).SerializeToString()


@pytest.mark.parametrize(
    "root_topic",
    ["opentakserver", "msh/ANZ", "msh/EU_868/AU"],
)
def test_channel_name_with_multi_level_root_topic(root_topic):
    # __init__ needs RabbitMQ and a database
    controller = MeshtasticController.__new__(MeshtasticController)
    controller.context = MagicMock()
    controller.context.app.config = {
        "OTS_MESHTASTIC_TOPIC": root_topic,
        "OTS_MESHTASTIC_DOWNLINK_CHANNELS": {"Test": PSK},
    }
    controller.logger = MagicMock()
    controller.rabbit_channel = MagicMock()
    controller.protobuf_to_cot = MagicMock()

    # RabbitMQ's MQTT plugin turns the "/" in MQTT topics into "."
    routing_key = f"{root_topic}/2/e/Test/!0811a88c".replace("/", ".")
    controller.on_message(None, MagicMock(routing_key=routing_key), None, encrypted_envelope())

    controller.protobuf_to_cot.assert_called_once()
    position = controller.protobuf_to_cot.call_args.args[0]
    assert (position.latitude_i, position.longitude_i) == (1, 2)
    # Not echoed back to the channel it came from
    controller.rabbit_channel.basic_publish.assert_not_called()


def test_url_safe_base64_psk_decrypts():
    key = url_safe_psk()
    psk = base64.urlsafe_b64encode(key).decode()
    assert "-" in psk or "_" in psk

    # __init__ needs RabbitMQ and a database
    controller = MeshtasticController.__new__(MeshtasticController)
    controller.context = MagicMock()
    controller.context.app.config = {
        "OTS_MESHTASTIC_TOPIC": "msh/ANZ",
        "OTS_MESHTASTIC_DOWNLINK_CHANNELS": {"Test": psk},
    }
    controller.logger = MagicMock()
    controller.rabbit_channel = MagicMock()
    controller.protobuf_to_cot = MagicMock()

    routing_key = "msh.ANZ.2.e.Test.!0811a88c"
    controller.on_message(None, MagicMock(routing_key=routing_key), None, encrypted_envelope(key))

    controller.protobuf_to_cot.assert_called_once()
    position = controller.protobuf_to_cot.call_args.args[0]
    assert (position.latitude_i, position.longitude_i) == (1, 2)
