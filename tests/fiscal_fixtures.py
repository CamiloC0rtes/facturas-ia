"""Fictitious but structurally complete DIAN invoices for fiscal identity tests.

Every identity field is explicit and can be omitted or altered one at a time.
NITs reuse the demo values with valid check digits. Not signed.
"""
import hashlib
import io
import zipfile
from xml.sax.saxutils import escape

import pymupdf


def cufe_for(numero: str) -> str:
    return hashlib.sha384(f"cufe-demo-{numero}".encode()).hexdigest()


def invoice_xml(*, numero="1024", prefix="FE", cufe=None, currency="COP", payable_currency=None,
                country="CO", type_code="01", issuer="900123456", issuer_dv="8",
                debtor="800987654", debtor_dv="4", subtotal="1000000.00", iva="190000.00",
                total="1190000.00", due="2026-12-03", response_code="02", response_cufe=None,
                declared_prefix=None, omit=()):
    cufe = cufe or cufe_for(prefix + numero)
    payable_currency = payable_currency or currency
    part = lambda key, xml: "" if key in omit else xml  # noqa: E731
    invoice = f"""<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
 xmlns:ext="urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2"
 xmlns:sts="dian:gov:co:facturaelectronica:Structures-2-1">
 <ext:UBLExtensions><ext:UBLExtension><ext:ExtensionContent><sts:DianExtensions>
  <sts:InvoiceControl><sts:AuthorizedInvoices>
   {part("prefix", f"<sts:Prefix>{prefix if declared_prefix is None else declared_prefix}</sts:Prefix>")}<sts:From>1</sts:From><sts:To>5000</sts:To>
  </sts:AuthorizedInvoices></sts:InvoiceControl>
 </sts:DianExtensions></ext:ExtensionContent></ext:UBLExtension></ext:UBLExtensions>
 <cbc:ID>{prefix}{numero}</cbc:ID><cbc:UUID schemeName="CUFE-SHA384">{cufe}</cbc:UUID>
 <cbc:IssueDate>2026-11-03</cbc:IssueDate>{part("due", f"<cbc:DueDate>{due}</cbc:DueDate>")}
 {part("type", f"<cbc:InvoiceTypeCode>{type_code}</cbc:InvoiceTypeCode>")}
 {part("currency", f"<cbc:DocumentCurrencyCode>{currency}</cbc:DocumentCurrencyCode>")}
 <cac:AccountingSupplierParty><cac:Party><cac:PartyTaxScheme>
  {part("country", f"<cac:RegistrationAddress><cac:Country><cbc:IdentificationCode>{country}</cbc:IdentificationCode></cac:Country></cac:RegistrationAddress>")}
  <cbc:CompanyID schemeID="{issuer_dv}" schemeName="31">{issuer}</cbc:CompanyID>
 </cac:PartyTaxScheme></cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party><cac:PartyTaxScheme>
  <cbc:CompanyID schemeID="{debtor_dv}" schemeName="31">{debtor}</cbc:CompanyID>
 </cac:PartyTaxScheme></cac:Party></cac:AccountingCustomerParty>
 <cac:TaxTotal><cbc:TaxAmount currencyID="{currency}">{iva}</cbc:TaxAmount><cac:TaxSubtotal>
  <cac:TaxCategory><cac:TaxScheme><cbc:ID>01</cbc:ID></cac:TaxScheme></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>
 <cac:LegalMonetaryTotal><cbc:LineExtensionAmount currencyID="{currency}">{subtotal}</cbc:LineExtensionAmount>
  <cbc:PayableAmount currencyID="{payable_currency}">{total}</cbc:PayableAmount></cac:LegalMonetaryTotal>
</Invoice>"""
    response = f"""<ApplicationResponse xmlns="urn:oasis:names:specification:ubl:schema:xsd:ApplicationResponse-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cac:DocumentResponse><cac:Response><cbc:ResponseCode>{response_code}</cbc:ResponseCode>
 <cbc:Description>Documento validado por la DIAN (ficticio)</cbc:Description></cac:Response>
 <cac:DocumentReference><cbc:ID>{prefix}{numero}</cbc:ID><cbc:UUID>{response_cufe or cufe}</cbc:UUID></cac:DocumentReference>
 </cac:DocumentResponse>
</ApplicationResponse>"""
    response_part = "" if "response" in omit else f"""
 <cac:ParentDocumentLineReference><cac:DocumentReference><cac:Attachment><cac:ExternalReference>
 <cbc:Description>{escape(response)}</cbc:Description>
 </cac:ExternalReference></cac:Attachment></cac:DocumentReference></cac:ParentDocumentLineReference>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<AttachedDocument xmlns="urn:oasis:names:specification:ubl:schema:xsd:AttachedDocument-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
 <cac:Attachment><cac:ExternalReference><cbc:Description>{escape(invoice)}</cbc:Description>
 </cac:ExternalReference></cac:Attachment>{response_part}
</AttachedDocument>""".encode()


def pdf_with(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    for i in range(0, len(text), 80):
        page.insert_text((40, 60 + 14 * (i // 80)), text[i:i + 80], fontsize=9)
    return doc.tobytes()


def invoice_zip(**kwargs) -> bytes:
    xml = invoice_xml(**kwargs)
    numero, prefix = kwargs.get("numero", "1024"), kwargs.get("prefix", "FE")
    cufe = kwargs.get("cufe") or cufe_for(prefix + numero)
    pdf = pdf_with(f"Factura {prefix}{numero} Total 1.190.000 CUFE: {cufe}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"fv{numero}.pdf", pdf)
        z.writestr(f"ad{numero}.xml", xml)
    return buf.getvalue()
