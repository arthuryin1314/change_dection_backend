from schemas.exports.pdf import PdfSource
from services.binary_change import report as binary_report
from services.change import report as classification_report


def report_service(source: PdfSource):
    return classification_report if source == "classification_change" else binary_report
