"""A roll receipt laid out from the same drawing commands in preview and reprint."""
import base64
from decimal import Decimal
from io import BytesIO

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas


def clean(value):
    return " ".join(str(value or "").split())


def wrapped(text, space, font, size):
    """Split unbreakable identifiers as well as natural language, by actual glyph widths."""
    line = ""
    for word in clean(text).split():
        new = f"{line} {word}".strip()
        if stringWidth(new, font, size) <= space:
            line = new
            continue
        if line:
            yield line
        line = ""
        for char in word:
            if line and stringWidth(line + char, font, size) > space:
                yield line
                line = ""
            line += char
    if line:
        yield line


class Roll:
    def __init__(self, width_mm):
        self.width = width_mm * mm
        self.margin = (3 if width_mm == 58 else 4) * mm
        self.inner = self.width - 2 * self.margin
        self.size = 8 if width_mm == 58 else 9
        self.used = self.margin
        self.commands = []

    def text(self, value, *, bold=False, center=False, size=None):
        font = "Helvetica-Bold" if bold else "Helvetica"
        size = size or self.size
        for line in wrapped(value, self.inner, font, size):
            self.columns([(line, self.inner / 2 if center else 0, "center" if center else "left")], font, size)

    def columns(self, columns, font, size):
        self.used += size
        self.commands.append(("text", self.used, columns, font, size))
        self.used += 3

    def rule(self):
        self.used += 4
        self.commands.append(("rule", self.used))
        self.used += 5

    def amount(self, name, amount, *, bold=False, large=False):
        font = "Helvetica-Bold" if bold else "Helvetica"
        size = self.size + (3 if large else 0)
        if stringWidth(name + "  " + amount, font, size) > self.inner:
            self.text(name, bold=bold)
            name = ""
        self.columns([(name, 0, "left"), (amount, self.inner, "right")], font, size)

    def logo(self, data_url):
        if data_url:
            image = ImageReader(BytesIO(base64.b64decode(data_url.split(",", 1)[1], validate=True)))
            w, h = image.getSize()
            scale = min(self.inner * .8 / w, 19 * mm / h)
            self.commands.append(("logo", self.used, image, w * scale, h * scale))
            self.used += h * scale + 5

    def qr(self, value):
        size = min(self.inner, 32 * mm)
        # SEE del Contribuyente, Anexo 6 §6.4: QR with Q error correction.
        qr = QrCodeWidget(value, barLevel="Q", barBorder=4, barWidth=size, barHeight=size)
        image = Drawing(size, size)
        image.add(qr)
        self.commands.append(("qr", self.used, image, size))
        self.used += size

    def pdf(self, title):
        height = self.used + self.margin
        out = BytesIO()
        canvas = Canvas(out, pagesize=(self.width, height), invariant=1)
        canvas.setTitle(title)
        for kind, offset, *args in self.commands:
            y = height - offset
            if kind == "text":
                columns, font, size = args
                canvas.setFont(font, size)
                for value, x, align in columns:
                    draw = {"left": canvas.drawString, "center": canvas.drawCentredString, "right": canvas.drawRightString}[align]
                    draw(self.margin + x, y, value)
            elif kind == "rule":
                canvas.setLineWidth(.45)
                canvas.line(self.margin, y, self.width - self.margin, y)
            elif kind == "logo":
                image, w, h = args
                canvas.drawImage(image, (self.width-w)/2, y-h, w, h)
            elif kind == "qr":
                image, size = args
                renderPDF.draw(image, canvas, (self.width-size)/2, y-size)
        canvas.showPage()
        canvas.save()
        return out.getvalue()


def decimal_text(value):
    number = Decimal(value)
    return format(number.normalize(), "f")


def price(value):
    number = Decimal(value)
    return format(number, ".2f") if number == number.quantize(Decimal(".01")) else decimal_text(number)


def render_receipt(data, presentation, width, *, environment):
    if environment not in {"sample", "development", "production"}:
        raise ValueError("Ambiente del comprobante no admitido")
    roll = Roll(width)
    roll.logo(presentation.get("logo_data_url"))
    roll.text(data["issuer_name"], bold=True, center=True, size=roll.size+2)
    roll.text(f"RUC {data['ruc']}", center=True)
    roll.text(data["address"], center=True)
    roll.rule()
    title = "FACTURA ELECTRÓNICA" if data["type"] == "01" else "BOLETA DE VENTA ELECTRÓNICA"
    roll.text(title, bold=True, center=True, size=roll.size+1)
    roll.text(data["id"], bold=True, center=True, size=roll.size+2)
    roll.text(presentation.get("subtitle"), center=True)
    if environment != "production":
        label = "MUESTRA" if environment == "sample" else "DESARROLLO"
        roll.text(f"{label} · SIN VALOR TRIBUTARIO", center=True, size=7)
    roll.rule()
    roll.text(f"Emisión: {data['datetime']}")
    roll.text(f"Vendedor: {presentation['seller']}")
    roll.text(f"Cliente: {data['customer_name']}" if data["customer_name"] else "Cliente: consumidor final")
    if data["customer_doc"]:
        roll.text(data["customer_doc"])
    roll.rule()
    wide = width == 80
    desc_x, unit_x = roll.inner*.15, roll.inner*(.77 if wide else .57)
    columns = [("Cant.", 0, "left")]
    if wide:
        columns.append(("Descripción", desc_x, "left"))
    columns.extend([("P. unit.", unit_x, "right"), ("Importe", roll.inner, "right")])
    roll.columns(columns, "Helvetica-Bold", roll.size)
    for item in data["items"]:
        qty, unit, total = decimal_text(item["qty"]), price(item["price"]), price(item["total"])
        values = [(qty, 0, "left"), (unit, unit_x, "right"), (total, roll.inner, "right")]
        desc_width = unit_x - desc_x - stringWidth(unit + "  ", "Helvetica", roll.size)
        if (wide and desc_width > roll.inner*.19 and stringWidth(qty+" ", "Helvetica", roll.size) <= desc_x
                and stringWidth(total+" ", "Helvetica", roll.size) <= roll.inner-unit_x):
            lines = iter(wrapped(item["description"], desc_width, "Helvetica", roll.size))
            roll.columns(values + [(next(lines, ""), desc_x, "left")], "Helvetica", roll.size)
            for line in lines:
                roll.columns([(line, desc_x, "left")], "Helvetica", roll.size)
        elif (stringWidth(qty + "  " + unit, "Helvetica", roll.size) > unit_x or
                stringWidth(total + "  ", "Helvetica", roll.size) > roll.inner-unit_x):
            roll.text(item["description"], bold=True)
            roll.text(f"{qty} x {unit}")
            roll.amount("Importe", total)
        else:
            roll.text(item["description"], bold=True)
            roll.columns(values, "Helvetica", roll.size)
        roll.used += 3
    roll.rule()
    if data.get("discount_included"):
        roll.amount("Descuento ya incluido", price(data["discount_included"]))
    if not data["nrus"]:
        for label, value in data["tax_summary"]:
            roll.amount(label, price(value))
    roll.amount("TOTAL", "S/ " + price(data["total"]), bold=True, large=True)
    roll.text(data.get("legend"), size=roll.size-1)
    if presentation["payment_methods"] or data.get("terms"):
        roll.rule()
        if presentation["payment_methods"]:
            roll.text("Pago: " + ", ".join(presentation["payment_methods"]))
        if data.get("terms"):
            roll.text("Forma de pago: " + data["terms"])
    if presentation.get("footer"):
        roll.rule()
        for line in presentation["footer"].splitlines():
            roll.text(line, center=True)
    roll.rule()
    roll.qr(data["qr"])
    roll.text(data["id"], bold=True, center=True, size=roll.size)
    if environment == "sample":
        roll.text("QR de muestra", center=True, size=7)
    else:
        roll.text(f"Representación impresa de la {title.lower()}.", center=True, size=7)
    if environment == "production":
        roll.text("Consulta y descarga tu comprobante en", center=True, size=7)
        roll.text("apisunat.com/buscar", bold=True, center=True, size=8)
    return roll.pdf(f"{title} {data['id']}")
