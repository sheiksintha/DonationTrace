import io
import re
from xml.sax.saxutils import escape
from django.utils import timezone
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable


_CONTROL_CHAR_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def _escape_pdf_text(value, default=''):
    """Escape dynamic text for ReportLab's XML Paragraph parser while preserving Unicode."""
    if value is None:
        text = default
    else:
        text = str(value)
        if not text:
            text = default
    text = _CONTROL_CHAR_RE.sub('', text)
    return escape(text, {'"': '&quot;', "'": '&apos;'})


def _safe_paragraph(value, style, default=''):
    """Construct a ReportLab Paragraph safely from untrusted or DB-derived text."""
    return Paragraph(_escape_pdf_text(value, default=default), style)


def generate_donations_pdf(donations):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=20,
        leading=24,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=10,
        leading=14,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=12,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — Comprehensive Donations Report", title_style))
    elements.append(Paragraph(f"Generated on {timezone.now():%B %d, %Y at %I:%M %p} | Live Audit Report", subtitle_style))
    elements.append(Spacer(1, 15))

    # Summary metrics
    total_count = donations.count()
    money_count = donations.filter(donation_type='MONEY').count()
    material_count = donations.filter(donation_type='MATERIAL').count()
    delivered_count = donations.filter(status='DELIVERED').count()

    summary_text = f"<b>Total Records:</b> {total_count} &nbsp;|&nbsp; <b>Money Donations:</b> {money_count} &nbsp;|&nbsp; <b>Material Donations:</b> {material_count} &nbsp;|&nbsp; <b>Delivered:</b> {delivered_count}"
    elements.append(Paragraph(summary_text, subtitle_style))
    elements.append(Spacer(1, 12))

    data = [[
        Paragraph("Donation Code", header_style),
        Paragraph("Type", header_style),
        Paragraph("Item / Amount", header_style),
        Paragraph("Campaign", header_style),
        Paragraph("Relief Camp", header_style),
        Paragraph("Status", header_style),
        Paragraph("Created Date", header_style),
    ]]

    for d in donations:
        if d.donation_type == 'MONEY':
            item_amt = f"₹{d.amount:,.2f}" if d.amount is not None else "—"
        else:
            qty = "" if d.quantity is None else str(d.quantity)
            unit = "" if d.unit is None else str(d.unit)
            item = "" if d.item_name is None else str(d.item_name)
            item_amt = " ".join(part for part in (qty, unit, item) if part) or "—"
        camp_name = d.relief_camp.name if d.relief_camp and d.relief_camp.name else "Pending Allocation"
        created_str = d.created_at.strftime('%Y-%m-%d %H:%M') if d.created_at else "—"
        data.append([
            _safe_paragraph(d.donation_code, cell_style, default="—"),
            _safe_paragraph(d.get_donation_type_display(), cell_style, default="—"),
            _safe_paragraph(item_amt, cell_style, default="—"),
            _safe_paragraph(d.campaign, cell_style, default="—"),
            _safe_paragraph(camp_name, cell_style, default="Pending Allocation"),
            _safe_paragraph(d.get_status_display(), cell_style, default="—"),
            _safe_paragraph(created_str, cell_style, default="—"),
        ])

    table = Table(data, colWidths=[90, 65, 120, 140, 130, 85, 110])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f766e')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer


def generate_requirements_pdf(requirements):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=12,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — Relief Requirements Needs Report", title_style))
    elements.append(Paragraph(f"Generated on {timezone.now():%B %d, %Y at %I:%M %p}", subtitle_style))
    elements.append(Spacer(1, 15))

    data = [[
        Paragraph("Relief Camp", header_style),
        Paragraph("Item Needed", header_style),
        Paragraph("Required", header_style),
        Paragraph("Received", header_style),
        Paragraph("Remaining", header_style),
        Paragraph("Priority", header_style),
        Paragraph("Status", header_style),
    ]]

    for r in requirements:
        status_text = "FULFILLED" if r.is_fulfilled else f"{r.progress_percentage}% Met"
        camp_name = r.camp.name if getattr(r, 'camp', None) and r.camp.name else "—"
        unit = "" if r.unit is None else str(r.unit)
        req_qty = f"{r.required_quantity} {unit}".strip() if r.required_quantity is not None else "—"
        rec_qty = f"{r.received_quantity} {unit}".strip() if r.received_quantity is not None else "—"
        rem_qty = f"{r.remaining_quantity} {unit}".strip() if r.remaining_quantity is not None else "—"
        data.append([
            _safe_paragraph(camp_name, cell_style, default="—"),
            _safe_paragraph(r.item_name, cell_style, default="—"),
            _safe_paragraph(req_qty, cell_style, default="—"),
            _safe_paragraph(rec_qty, cell_style, default="—"),
            _safe_paragraph(rem_qty, cell_style, default="—"),
            _safe_paragraph(r.get_priority_display(), cell_style, default="—"),
            _safe_paragraph(status_text, cell_style, default="—"),
        ])

    table = Table(data, colWidths=[110, 95, 75, 75, 75, 55, 55])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e3a8a')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer


def generate_audit_pdf(tracking_events):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — Transaction Audit Trail History", title_style))
    elements.append(Paragraph(f"Immutable audit log records generated {timezone.now():%B %d, %Y at %I:%M %p}", subtitle_style))
    elements.append(Spacer(1, 15))

    data = [[
        Paragraph("Timestamp", header_style),
        Paragraph("Donation ID", header_style),
        Paragraph("Status Transition", header_style),
        Paragraph("Location / Node", header_style),
        Paragraph("Logged By", header_style),
        Paragraph("Audit Remarks / Reference", header_style),
    ]]

    for ev in tracking_events:
        updater = ev.updated_by.username if getattr(ev, 'updated_by', None) and ev.updated_by.username else (ev.updated_by_name or "System Audit")
        ts_str = ev.timestamp.strftime('%Y-%m-%d %H:%M:%S') if ev.timestamp else "—"
        don_code = ev.donation.donation_code if getattr(ev, 'donation', None) and ev.donation.donation_code else "—"
        data.append([
            _safe_paragraph(ts_str, cell_style, default="—"),
            _safe_paragraph(don_code, cell_style, default="—"),
            _safe_paragraph(ev.get_status_display(), cell_style, default="—"),
            _safe_paragraph(ev.location, cell_style, default="—"),
            _safe_paragraph(updater, cell_style, default="System Audit"),
            _safe_paragraph(ev.remarks, cell_style, default="Status verified and logged."),
        ])

    table = Table(data, colWidths=[105, 95, 100, 130, 90, 220])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#334155')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer


def generate_payment_proofs_pdf(payment_proofs):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — UPI Payment Proof Verification Ledger", title_style))
    elements.append(Paragraph(f"Official audit log of verified transaction IDs generated {timezone.now():%B %d, %Y at %I:%M %p}", subtitle_style))
    elements.append(Spacer(1, 15))

    data = [[
        Paragraph("Donation Code", header_style),
        Paragraph("Donor", header_style),
        Paragraph("Transaction / UTR ID", header_style),
        Paragraph("Amount", header_style),
        Paragraph("OCR Confidence", header_style),
        Paragraph("Verification Status", header_style),
        Paragraph("Uploaded Date", header_style),
    ]]

    for p in payment_proofs:
        don = getattr(p, 'donation', None)
        if p.detected_amount is not None:
            amt = f"₹{p.detected_amount:,.2f}"
        elif don is not None and don.amount is not None:
            amt = f"₹{don.amount:,.2f}"
        else:
            amt = "—"
        donor_name = (don.donor_name or (don.donor.username if don.donor else "Anonymous")) if don is not None else "Anonymous"
        don_code = don.donation_code if don is not None and don.donation_code else "—"
        conf_str = f"{p.ocr_confidence}%" if p.ocr_confidence is not None else "—"
        uploaded_str = p.uploaded_at.strftime('%Y-%m-%d %H:%M') if p.uploaded_at else "—"
        data.append([
            _safe_paragraph(don_code, cell_style, default="—"),
            _safe_paragraph(donor_name, cell_style, default="Anonymous"),
            _safe_paragraph(p.transaction_id, cell_style, default="—"),
            _safe_paragraph(amt, cell_style, default="—"),
            _safe_paragraph(conf_str, cell_style, default="—"),
            _safe_paragraph(p.get_verification_status_display(), cell_style, default="—"),
            _safe_paragraph(uploaded_str, cell_style, default="—"),
        ])

    table = Table(data, colWidths=[100, 110, 140, 90, 95, 115, 90])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0284c7')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer


def generate_delivery_proofs_pdf(delivery_proofs):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — Ground Delivery Proofs Log", title_style))
    elements.append(Paragraph(f"Camp ground delivery evidence records generated {timezone.now():%B %d, %Y at %I:%M %p}", subtitle_style))
    elements.append(Spacer(1, 15))

    data = [[
        Paragraph("Donation Code", header_style),
        Paragraph("Delivered Item / Value", header_style),
        Paragraph("Relief Camp", header_style),
        Paragraph("Recorded By", header_style),
        Paragraph("Status", header_style),
        Paragraph("Caption / Notes", header_style),
        Paragraph("Confirmed Date", header_style),
    ]]

    for d in delivery_proofs:
        don = getattr(d, 'donation', None)
        camp_name = don.relief_camp.name if don is not None and don.relief_camp and don.relief_camp.name else "—"
        uploader = (d.uploaded_by.get_full_name() or d.uploaded_by.username) if getattr(d, 'uploaded_by', None) else "Ground Team"
        don_code = don.donation_code if don is not None and don.donation_code else "—"
        item_val = don.display_item_or_amount if don is not None else "—"
        uploaded_str = d.uploaded_at.strftime('%Y-%m-%d %H:%M') if d.uploaded_at else "—"
        data.append([
            _safe_paragraph(don_code, cell_style, default="—"),
            _safe_paragraph(item_val, cell_style, default="—"),
            _safe_paragraph(camp_name, cell_style, default="—"),
            _safe_paragraph(uploader, cell_style, default="Ground Team"),
            _safe_paragraph(d.get_verification_status_display(), cell_style, default="—"),
            _safe_paragraph(d.caption, cell_style, default="Ground receipt confirmed."),
            _safe_paragraph(uploaded_str, cell_style, default="—"),
        ])

    table = Table(data, colWidths=[100, 120, 120, 100, 90, 120, 90])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#059669')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer


def generate_state_impact_pdf(state_stats):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Heading1'],
        fontName='Helvetica-Bold',
        fontSize=18,
        leading=22,
        textColor=colors.HexColor('#0f172a'),
    )
    subtitle_style = ParagraphStyle(
        'DocSub',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748b'),
    )
    cell_style = ParagraphStyle(
        'Cell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=12,
        textColor=colors.HexColor('#1e293b'),
    )
    header_style = ParagraphStyle(
        'HeaderCell',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.white,
    )

    elements = []
    elements.append(Paragraph("DonationTrace — State-Wise Donation Impact Report", title_style))
    elements.append(Paragraph(f"India-wide disaster relief distribution report generated {timezone.now():%B %d, %Y at %I:%M %p}", subtitle_style))
    elements.append(Spacer(1, 15))

    data = [[
        Paragraph("Indian State / UT", header_style),
        Paragraph("Total Donations", header_style),
        Paragraph("Total Money Contributed", header_style),
        Paragraph("Material Pledges", header_style),
    ]]

    for s in state_stats:
        state_name = s.get('state') if isinstance(s, dict) else getattr(s, 'state', None)
        cnt = (s.get('count') if isinstance(s, dict) else getattr(s, 'count', 0))
        money = (s.get('money') if isinstance(s, dict) else getattr(s, 'money', 0))
        materials = (s.get('materials') if isinstance(s, dict) else getattr(s, 'materials', 0))
        data.append([
            _safe_paragraph(state_name, cell_style, default="Unknown"),
            _safe_paragraph(0 if cnt is None else cnt, cell_style, default="0"),
            _safe_paragraph(f"₹{(money or 0):,.2f}", cell_style, default="₹0.00"),
            _safe_paragraph(0 if materials is None else materials, cell_style, default="0"),
        ])

    table = Table(data, colWidths=[200, 100, 130, 110])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e293b')),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#cbd5e1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    return buffer
