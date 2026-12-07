"""Fiscal identity for durable drafts (PR-05b).

Only a DIAN electronic invoice XML can provide the identity needed for a
charge draft. Every field must be explicit in the document: country, document
type, issuer NIT, explicit prefix, consecutive number, CUFE, currency, debtor,
payable amount and due date. Nothing is assumed (no default COP, no empty
prefix, no 30-day due date). PDF/LLM extractions never produce a verified
identity.

Verification is a policy, chosen explicitly at startup:

- ``NoVerification`` (default): nothing is verified; every automatic decision
  goes to human review, as in PR-04.
- ``StructuralXmlVerification`` (``FACTURAS_FISCAL_VERIFIER=xml-structural-unsigned``):
  accepts a complete, internally consistent XML whose DIAN ApplicationResponse
  says 02 and references the same CUFE. It does NOT verify the XAdES signature
  or query the DIAN, so a forged XML would pass. For fixtures and demos only;
  cryptographic verification and production policy are PR-08.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree as ET

from .dian_xml import APP_RESPONSE_NS, NS, VALIDADO, _invoice
from .invoice_repository import DraftData, FiscalIdentity

STS = "dian:gov:co:facturaelectronica:Structures-2-1"
STRUCTURAL = "xml-structural-unsigned"


@dataclass(frozen=True)
class VerifiedInvoice:
    identity: FiscalIdentity
    draft: DraftData
    method: str


@dataclass(frozen=True)
class Unverified:
    reason: str


def _txt(node, path):
    el = node.find(path, NS) if node is not None else None
    return el.text.strip() if el is not None and el.text and el.text.strip() else None


def _tax_id(party):
    """NIT digits without check digit; None unless explicit and numeric."""
    el = party.find(".//cac:PartyTaxScheme/cbc:CompanyID", NS) if party is not None else None
    value = el.text.strip() if el is not None and el.text else ""
    return value if re.fullmatch(r"\d{5,15}", value) else None


def _date(value):
    if not value or value.startswith("0001"):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _application_responses(*xmls):
    """(code, referenced CUFE) of every DIAN ApplicationResponse in the package."""
    found = []
    for xml in xmls:
        try:
            root = ET.fromstring(xml)
        except Exception:  # noqa: BLE001 - non-XML attachments are ignored
            continue
        candidates = [root] if root.tag == f"{{{APP_RESPONSE_NS}}}ApplicationResponse" else []
        for desc in root.iterfind(".//cbc:Description", NS):
            if desc.text and "<ApplicationResponse" in desc.text:
                try:
                    candidates.append(ET.fromstring(desc.text.strip().encode("utf-8")))
                except Exception:  # noqa: BLE001
                    continue
        for response in candidates:
            for doc in response.iterfind("cac:DocumentResponse", NS):
                code = _txt(doc, "cac:Response/cbc:ResponseCode")
                ref = _txt(doc, "cac:DocumentReference/cbc:UUID")
                if code:
                    found.append((code, ref.lower() if ref else None))
    return found


def identity_from_xml(xml: bytes, *others: bytes) -> VerifiedInvoice | Unverified:
    """Structural identity. Returns the first missing/inconsistent field as reason."""
    try:
        inv = _invoice(xml)
    except Exception:  # noqa: BLE001
        return Unverified("xml_no_legible")
    supplier = inv.find("cac:AccountingSupplierParty/cac:Party", NS)
    customer = inv.find("cac:AccountingCustomerParty/cac:Party", NS)

    country = _txt(supplier, ".//cac:Country/cbc:IdentificationCode") if supplier is not None else None
    if not country or not re.fullmatch(r"[A-Z]{2}", country):
        return Unverified("pais_emisor_ausente")
    issuer = _tax_id(supplier)
    if issuer is None:
        return Unverified("nit_emisor_ausente")
    doc_type = _txt(inv, "cbc:InvoiceTypeCode")
    if not doc_type:
        return Unverified("tipo_documento_ausente")
    prefix_el = inv.find(f".//{{{STS}}}InvoiceControl/{{{STS}}}AuthorizedInvoices/{{{STS}}}Prefix")
    if prefix_el is None:
        return Unverified("prefijo_ausente")  # explicit element required; never inferred
    prefix = (prefix_el.text or "").strip()
    full_id = _txt(inv, "cbc:ID")
    if not full_id or not full_id.startswith(prefix) or len(full_id) == len(prefix):
        return Unverified("prefijo_no_coincide")
    number = full_id[len(prefix):]
    cufe = _txt(inv, "cbc:UUID")
    if not cufe or not re.fullmatch(r"[0-9a-fA-F]{96}", cufe):
        return Unverified("cufe_invalido")
    cufe = cufe.lower()
    currency = _txt(inv, "cbc:DocumentCurrencyCode")
    if not currency or not re.fullmatch(r"[A-Z]{3}", currency):
        return Unverified("moneda_ausente")
    payable = inv.find("cac:LegalMonetaryTotal/cbc:PayableAmount", NS)
    if payable is None or not payable.text:
        return Unverified("monto_ausente")
    if payable.get("currencyID") != currency:
        return Unverified("moneda_inconsistente")
    try:
        amount = Decimal(payable.text.strip())
    except InvalidOperation:
        return Unverified("monto_invalido")
    if not amount.is_finite() or amount <= 0:
        return Unverified("monto_invalido")
    debtor = _tax_id(customer)
    if debtor is None:
        return Unverified("deudor_ausente")
    due = _date(_txt(inv, "cbc:DueDate") or _txt(inv, "cac:PaymentMeans/cbc:PaymentDueDate"))
    if due is None:
        return Unverified("vencimiento_ausente")

    responses = _application_responses(xml, *others)
    if not responses:
        return Unverified("sin_respuesta_dian")
    if any(code != VALIDADO for code, _ in responses):
        return Unverified("respuesta_dian_no_validada")
    if any(ref != cufe for _, ref in responses):
        return Unverified("respuesta_dian_otro_cufe")
    try:
        identity = FiscalIdentity(country, issuer, doc_type, prefix, number, cufe)
        draft = DraftData(amount, currency, debtor, due)
    except ValueError:
        return Unverified("identidad_no_canonica")
    return VerifiedInvoice(identity, draft, STRUCTURAL)


def _package(media_type: str, payload: bytes):
    if media_type == "xml":
        return payload, []
    if media_type == "zip":
        from .paquete import PaqueteInvalido, leer_zip
        try:
            paq = leer_zip(payload)
        except PaqueteInvalido:
            return None, []
        return paq.xml_factura, paq.otros_xml
    return None, []


class NoVerification:
    name = "none"

    def verify(self, media_type: str, payload: bytes) -> VerifiedInvoice | Unverified:
        return Unverified("verificacion_fiscal_no_configurada")


class StructuralXmlVerification:
    """Unsigned structural check. Not authenticity: see module docstring."""
    name = STRUCTURAL

    def verify(self, media_type: str, payload: bytes) -> VerifiedInvoice | Unverified:
        xml, others = _package(media_type, payload)
        if xml is None:
            return Unverified("sin_xml_dian")
        return identity_from_xml(xml, *others)


def verifier_from_env():
    name = os.getenv("FACTURAS_FISCAL_VERIFIER", "none").strip()
    if name in ("", "none"):
        return NoVerification()
    if name == STRUCTURAL:
        return StructuralXmlVerification()
    raise ValueError(f"unknown FACTURAS_FISCAL_VERIFIER: {name!r}")
