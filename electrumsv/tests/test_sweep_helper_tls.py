import ssl

from electrumsv.gui.qt import sweep_helper


def test_normal_tls_requires_certificate_and_hostname_verification():
    ctx = sweep_helper.create_ssl_context("sv.electrumr.sv")

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_normal_tls_does_not_disable_hostname_verification():
    ctx = sweep_helper.create_ssl_context("sv3.satoshi.io")

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_normal_tls_uses_default_ca_certificates():
    ctx = sweep_helper.create_ssl_context("sv.electrumr.sv")

    assert ctx.get_ca_certs()
