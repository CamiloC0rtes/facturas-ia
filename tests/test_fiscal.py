"""Fiscal identity extraction and verification policy (no database)."""
from datetime import date
from decimal import Decimal

import pytest

from facturas.fiscal import (
    STRUCTURAL, NoVerification, StructuralXmlVerification, Unverified, VerifiedInvoice,
    identity_from_xml, verifier_from_env,
)
from facturas.models import Decision
from facturas.pipeline import Pipeline
from fiscal_fixtures import cufe_for, invoice_xml, invoice_zip


def test_complete_xml_yields_explicit_identity_and_passes_rules():
    verdict = identity_from_xml(invoice_xml())
    assert isinstance(verdict, VerifiedInvoice) and verdict.method == STRUCTURAL
    identity, draft = verdict.identity, verdict.draft
    assert identity.business_key == ("CO", "900123456", "01", "FE", "1024")
    assert identity.cufe == cufe_for("FE1024")
    assert (draft.amount, draft.currency, draft.debtor_tax_id, draft.due_date) == (
        Decimal("1190000.00"), "COP", "800987654", date(2026, 12, 3))
    # The same document is approved by the existing domain rules.
    result = Pipeline().procesar(None, "f.xml", xml=invoice_xml())
    assert result.decision == Decision.AUTOMATICO and result.fuente == "xml_dian"


@pytest.mark.parametrize("kwargs, reason", [
    (dict(omit={"country"}), "pais_emisor_ausente"),
    (dict(omit={"type"}), "tipo_documento_ausente"),
    (dict(omit={"prefix"}), "prefijo_ausente"),
    (dict(omit={"currency"}), "moneda_ausente"),
    (dict(omit={"due"}), "vencimiento_ausente"),
    (dict(omit={"response"}), "sin_respuesta_dian"),
    (dict(payable_currency="USD"), "moneda_inconsistente"),
    (dict(response_code="04"), "respuesta_dian_no_validada"),
    (dict(response_cufe="f" * 96), "respuesta_dian_otro_cufe"),
    (dict(cufe="abc123"), "cufe_invalido"),
    (dict(issuer="9001-23"), "nit_emisor_ausente"),
    (dict(total="0.00", subtotal="0.00", iva="0.00"), "monto_invalido"),
])
def test_missing_or_inconsistent_fields_are_never_assumed(kwargs, reason):
    assert identity_from_xml(invoice_xml(**kwargs)) == Unverified(reason)


def test_prefix_must_match_the_document_number():
    assert identity_from_xml(invoice_xml(declared_prefix="SETP")) == Unverified(
        "prefijo_no_coincide")
    # The whole ID cannot be "the prefix" with an empty consecutive.
    assert identity_from_xml(invoice_xml(declared_prefix="FE1024")) == Unverified(
        "prefijo_no_coincide")
    # An explicit empty prefix is a statement, not an assumption.
    empty = invoice_xml(prefix="", numero="1024")
    verdict = identity_from_xml(empty)
    assert isinstance(verdict, VerifiedInvoice) and verdict.identity.prefix == ""


def test_policies():
    assert NoVerification().verify("xml", invoice_xml()) == Unverified(
        "verificacion_fiscal_no_configurada")
    structural = StructuralXmlVerification()
    assert isinstance(structural.verify("zip", invoice_zip()), VerifiedInvoice)
    assert structural.verify("pdf", b"%PDF") == Unverified("sin_xml_dian")
    assert structural.verify("zip", b"not a zip") == Unverified("sin_xml_dian")


def test_verifier_selection_fails_fast(monkeypatch):
    monkeypatch.delenv("FACTURAS_FISCAL_VERIFIER", raising=False)
    assert isinstance(verifier_from_env(), NoVerification)
    monkeypatch.setenv("FACTURAS_FISCAL_VERIFIER", STRUCTURAL)
    assert isinstance(verifier_from_env(), StructuralXmlVerification)
    monkeypatch.setenv("FACTURAS_FISCAL_VERIFIER", "dian-signed")
    with pytest.raises(ValueError):
        verifier_from_env()


def test_draft_must_match_the_approved_extraction():
    from facturas.finalization import _consistency
    result = Pipeline().procesar(None, "f.xml", xml=invoice_xml())
    verified = identity_from_xml(invoice_xml())
    assert _consistency(result, verified) is None
    for field, value, problem in [
        ("total", Decimal("1190000.01"), "monto_inconsistente"),
        ("nit_cliente", "860002964-4", "deudor_inconsistente"),
        ("nit_emisor", "830000000-1", "emisor_inconsistente"),
        ("fecha_vencimiento", date(2026, 12, 4), "vencimiento_inconsistente"),
    ]:
        changed = result.model_copy(deep=True)
        getattr(changed.factura, field).valor = value
        assert _consistency(changed, verified) == problem
    without_draft = result.model_copy(deep=True)
    without_draft.cobro = None
    assert _consistency(without_draft, verified) == "sin_cobro_candidato"
