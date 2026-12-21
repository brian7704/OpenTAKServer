from cryptography import x509
from cryptography.x509.oid import NameOID


def tls_target_name(root_certificate_pem: bytes, common_name: str | None) -> str | None:
    """
    Returns the name to verify the federation server's certificate against, or None to verify
    against the host part of the connection address.

    The federate's common_name is prefilled from the uploaded certificate, which is normally the
    remote server's CA. A CA's own common name is never the name in the server certificate it
    signs, so overriding the target name with it makes every TLS handshake fail with a hostname
    mismatch. In that case the address is used instead. A common_name that the admin changed to
    something else (e.g. the server's hostname when connecting by IP) is still honoured.
    """
    if not common_name:
        return None

    try:
        ca_names = {
            attribute.value
            for certificate in x509.load_pem_x509_certificates(root_certificate_pem)
            for attribute in certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        }
    except ValueError:
        return common_name

    if common_name in ca_names:
        return None

    return common_name


def channel_options(root_certificate_pem: bytes, common_name: str | None) -> tuple:
    target_name = tls_target_name(root_certificate_pem, common_name)
    if target_name is None:
        return ()
    return (("grpc.ssl_target_name_override", target_name),)
