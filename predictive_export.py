"""Export a finished predictive run as PowerPoint, PDF, Excel or CSV.

Every format is built from the same stored run dictionary (result, narrative, data quality, KPIs), so numbers
always agree between the screen, the deck and the files.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pptx import Presentation
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt
from reportlab.graphics.charts.barcharts import HorizontalBarChart
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape

from data_story import safe_text
from predictive_insights import fmt, pct

NAVY, TERRACOTTA, GREY, LIGHT = RGBColor(0x1F, 0x3A, 0x5F), RGBColor(0xB5, 0x48, 0x34), RGBColor(0x6B, 0x72, 0x80), RGBColor(0xF4, 0xEF, 0xE9)
FORMATS = {"pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "pdf": "application/pdf",
           "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv",
           "py": "text/x-python"}
TASK_LABEL = {"regression": "Regression", "classification": "Classification", "clustering": "Clustering", "segmentation": "Customer segmentation",
              "anomaly": "Anomaly detection", "forecast": "Forecast"}


def clip(value: Any, limit: int = 90) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def metric_rows(run: Mapping[str, Any]) -> list[list[str]]:
    labels = {"rmse": "RMSE", "mae": "MAE", "mape": "MAPE (%)", "r2": "R²", "accuracy": "Accuracy", "precision": "Precision", "recall": "Recall",
              "f1": "F1 score", "roc_auc": "ROC-AUC", "clusters": "Clusters", "silhouette": "Silhouette", "segments": "Segments",
              "customers": "Customers", "anomalies": "Anomalies", "anomaly_rate": "Anomaly rate"}
    return [[labels.get(k, k), fmt(v, 4) if isinstance(v, (int, float)) else str(v)] for k, v in run["result"].get("metrics", {}).items() if v is not None]


def comparison_rows(result: Mapping[str, Any]) -> list[list[Any]]:
    return [[c["model"], c.get("cv_score"), c.get("accuracy"), c.get("precision"), c.get("recall"),
             c.get("f1"), c.get("roc_auc")] for c in result.get("candidates", []) if "accuracy" in c]


COMPARISON_COLUMNS = ["Model", "CV F1", "Accuracy", "Precision", "Recall", "F1", "ROC-AUC"]


# ------------------------------------------------------------------------------------------------ PPTX
class Deck:
    def __init__(self) -> None:
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = Inches(13.333), Inches(7.5)
        self.layout = self.prs.slide_layouts[6]

    def slide(self, title: str, subtitle: str = ""):
        slide = self.prs.slides.add_slide(self.layout)
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, self.prs.slide_width, Inches(0.12))
        bar.fill.solid(); bar.fill.fore_color.rgb = TERRACOTTA; bar.line.fill.background()
        self.text(slide, title, Inches(0.6), Inches(0.35), Inches(12.1), Inches(0.8), 30, True, NAVY)
        if subtitle:
            self.text(slide, subtitle, Inches(0.6), Inches(1.05), Inches(12.1), Inches(0.45), 14, False, GREY)
        return slide

    def text(self, slide, text: str, left, top, width, height, size: int = 16, bold: bool = False, color: RGBColor = NAVY, align=PP_ALIGN.LEFT):
        box = slide.shapes.add_textbox(left, top, width, height)
        frame = box.text_frame
        frame.word_wrap = True
        frame.vertical_anchor = MSO_ANCHOR.TOP
        paragraph = frame.paragraphs[0]
        paragraph.alignment = align
        run = paragraph.add_run()
        run.text = text
        run.font.size, run.font.bold, run.font.color.rgb = Pt(size), bold, color
        return box

    def bullets(self, slide, items: Sequence[str], left, top, width, height, size: int = 16):
        box = slide.shapes.add_textbox(left, top, width, height)
        frame = box.text_frame
        frame.word_wrap = True
        for position, item in enumerate(items):
            paragraph = frame.paragraphs[0] if position == 0 else frame.add_paragraph()
            paragraph.space_after = Pt(8)
            run = paragraph.add_run()
            run.text = "•  " + clip(item, 230)
            run.font.size, run.font.color.rgb = Pt(size), RGBColor(0x2D, 0x2D, 0x2D)
        return box

    def table(self, slide, columns: Sequence[str], rows: Sequence[Sequence[Any]], left, top, width, height, size: int = 12):
        rows = list(rows)[:14]
        shape = slide.shapes.add_table(len(rows) + 1, len(columns), left, top, width, height)
        table = shape.table
        for index, name in enumerate(columns):
            cell = table.cell(0, index)
            cell.text = clip(name, 30)
            cell.fill.solid(); cell.fill.fore_color.rgb = NAVY
            para = cell.text_frame.paragraphs[0]
            para.font.size, para.font.bold, para.font.color.rgb = Pt(size), True, RGBColor(255, 255, 255)
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row):
                cell = table.cell(r, c)
                cell.text = clip(fmt(value) if isinstance(value, float) else value, 40)
                cell.fill.solid(); cell.fill.fore_color.rgb = LIGHT if r % 2 else RGBColor(255, 255, 255)
                cell.text_frame.paragraphs[0].font.size = Pt(size)
        return table

    def card(self, slide, label: str, value: str, left, top, width=Inches(2.9), height=Inches(1.5)):
        shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, left, top, width, height)
        shape.fill.solid(); shape.fill.fore_color.rgb = LIGHT; shape.line.color.rgb = RGBColor(0xE2, 0xD8, 0xCC)
        self.text(slide, clip(value, 14), left, top + Inches(0.18), width, Inches(0.8), 30, True, NAVY, PP_ALIGN.CENTER)
        self.text(slide, clip(label, 30), left, top + Inches(0.95), width, Inches(0.4), 13, False, GREY, PP_ALIGN.CENTER)

    def chart(self, slide, kind, data, left, top, width, height, legend: bool = True, number_format: str = '#,##0'):
        frame = slide.shapes.add_chart(kind, left, top, width, height, data)
        chart = frame.chart
        chart.has_legend = legend
        if legend:
            chart.legend.position, chart.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
        try:
            chart.value_axis.tick_labels.number_format = number_format
            chart.value_axis.tick_labels.number_format_is_linked = False
            chart.value_axis.tick_labels.font.size = Pt(10)
            chart.category_axis.tick_labels.font.size = Pt(10)
        except (AttributeError, ValueError):
            pass
        return chart


def build_pptx(run: Mapping[str, Any]) -> bytes:
    result, narrative, quality = run["result"], run["narrative"], run.get("data_quality", {})
    deck = Deck()
    task = result["task"]
    when = datetime.fromtimestamp(run["created"], timezone.utc).strftime("%d %B %Y")

    cover = deck.prs.slides.add_slide(deck.layout)
    band = cover.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, deck.prs.slide_width, Inches(7.5))
    band.fill.solid(); band.fill.fore_color.rgb = NAVY; band.line.fill.background()
    deck.text(cover, "Predictive analytics report", Inches(0.8), Inches(2.3), Inches(11.5), Inches(1), 40, True, RGBColor(255, 255, 255))
    deck.text(cover, clip(run["name"], 90), Inches(0.8), Inches(3.4), Inches(11.5), Inches(0.8), 22, False, RGBColor(0xF2, 0xC8, 0xBE))
    deck.text(cover, f"{TASK_LABEL[task]} · {run.get('filename') or 'uploaded data'} · {when} · Sage Pilot", Inches(0.8), Inches(4.4), Inches(11.5), Inches(0.5), 14, False, RGBColor(0xDD, 0xDD, 0xDD))

    slide = deck.slide("Executive summary", f"{TASK_LABEL[task]} · {run['name'][:80]}")
    deck.text(slide, narrative["summary"], Inches(0.6), Inches(1.6), Inches(12.1), Inches(1.6), 19, False, RGBColor(0x2D, 0x2D, 0x2D))
    for position, item in enumerate(run["kpis"][:4]):
        deck.card(slide, item["label"], item["value"], Inches(0.6 + position * 3.08), Inches(3.5))
    deck.bullets(slide, narrative.get("drivers", [])[:2], Inches(0.6), Inches(5.3), Inches(12.1), Inches(1.6), 15)

    slide = deck.slide("Data quality", f"{quality.get('rows', 0):,} rows · {quality.get('columns', 0)} columns")
    deck.table(slide, ["Check", "Result"], [["Rows analysed", f"{quality.get('rows', 0):,}"], ["Columns", quality.get("columns", 0)],
                                             ["Missing cells", f"{quality.get('missing_cells', 0):,} ({quality.get('missing_pct', 0)}%)"],
                                             ["Duplicate rows", quality.get("duplicate_rows", 0)], ["Issues found at upload", quality.get("issues_found", 0)],
                                             ["Cleaned by Sage", "yes" if quality.get("cleaned") else "no"]], Inches(0.6), Inches(1.7), Inches(5.6), Inches(3), 13)
    notes = [f"{m['column']}: {m['missing_pct']}% missing" for m in quality.get("most_missing", [])[:4]] + list(quality.get("clean_steps", []))[:3]
    deck.text(slide, "What to know", Inches(6.7), Inches(1.7), Inches(6), Inches(0.4), 16, True, NAVY)
    deck.bullets(slide, notes or ["No missing values or cleaning steps to report."], Inches(6.7), Inches(2.2), Inches(6), Inches(4), 14)
    feats = result.get("features", {})
    if feats.get("protected"):
        deck.text(slide, "Protected from the model (personal data): " + ", ".join(feats["protected"][:6]), Inches(0.6), Inches(5.2), Inches(12), Inches(0.8), 12, False, GREY)

    slide = deck.slide("Key performance indicators")
    for position, item in enumerate(run["kpis"][:8]):
        deck.card(slide, item["label"], item["value"], Inches(0.6 + (position % 4) * 3.08), Inches(1.7 + (position // 4) * 1.9))

    if task == "forecast":
        history, forecast = result["history"], result["forecast"]
        shown = min(len(history["dates"]), 36)
        data = CategoryChartData()
        data.categories = history["dates"][-shown:] + forecast["dates"]
        pad = [None] * len(forecast["dates"])
        data.add_series("Actual", history["values"][-shown:] + pad)
        data.add_series("Forecast", [None] * (shown - 1) + [history["values"][-1]] + forecast["values"])
        data.add_series("Lower 95%", [None] * shown + forecast["lower"])
        data.add_series("Upper 95%", [None] * shown + forecast["upper"])
        slide = deck.slide("Forecast", f"{result['target']} · next {result['horizon']} {result.get('period_name', 'period')}(s) · {result['model']}")
        chart = deck.chart(slide, XL_CHART_TYPE.LINE, data, Inches(0.6), Inches(1.6), Inches(12.1), Inches(5.3))
        for series, color in zip(chart.plots[0].series, (NAVY, TERRACOTTA, RGBColor(0xC9, 0xB8, 0xA8), RGBColor(0xC9, 0xB8, 0xA8))):
            series.format.line.color.rgb = color
            series.smooth = False
        slide = deck.slide("Forecast detail", "Trend, seasonality and the numbers behind the chart")
        rows = [[forecast["dates"][i], forecast["values"][i], forecast["lower"][i], forecast["upper"][i]] for i in range(min(8, len(forecast["dates"])))]
        deck.table(slide, ["Period", "Forecast", "Lower 95%", "Upper 95%"], rows, Inches(0.6), Inches(1.7), Inches(6.4), Inches(3.8), 12)
        trend, season = result["trend"], result.get("seasonality")
        lines = [f"Trend: {trend['direction']} ({trend['pct_per_period']:+.2f}% per {result.get('period_name', 'period')})"]
        lines.append(f"Seasonality: peak {season['peak']}, low {season['trough']} (strength {fmt(season['strength'])})" if season else "Seasonality: not enough history to measure")
        lines.append(f"Interval: {forecast['interval']}")
        deck.bullets(slide, lines + result.get("warnings", [])[:2], Inches(7.4), Inches(1.7), Inches(5.4), Inches(4), 14)
    elif task == "regression":
        rows = result["table"]["rows"][:200]
        data = XyChartData()
        series = data.add_series("Test rows")
        for actual, predicted, _ in rows:
            series.add_data_point(actual, predicted)
        slide = deck.slide("Predicted vs actual", f"{result['target']} · 200 held-out rows · closer to the diagonal is better")
        deck.chart(slide, XL_CHART_TYPE.XY_SCATTER, data, Inches(0.6), Inches(1.6), Inches(12.1), Inches(5.3), legend=False)
    elif task == "classification":
        matrix = result["confusion_matrix"]
        slide = deck.slide("Confusion matrix", "Rows are the true class, columns the predicted class")
        labels = matrix["labels"][:8]
        deck.table(slide, ["True \\ predicted", *labels], [[labels[i], *matrix["matrix"][i][:8]] for i in range(len(labels))], Inches(0.6), Inches(1.7), Inches(12.1), Inches(4.8), 11)
        if comparison_rows(result):
            slide = deck.slide("Model comparison", "Selected by training cross-validation; other columns are held-out test metrics")
            deck.table(slide, COMPARISON_COLUMNS, comparison_rows(result), Inches(0.6), Inches(1.7), Inches(12.1), Inches(3.2), 12)
            deck.text(slide, f"Selected: {result['model']} (highest training CV weighted F1).",
                      Inches(0.6), Inches(5.2), Inches(12), Inches(0.5), 14, True, NAVY)
            for candidate in result.get("candidates", []):
                matrix = candidate.get("confusion_matrix")
                if not matrix:
                    continue
                labels = matrix["labels"][:8]
                slide = deck.slide("Confusion matrix: " + candidate["model"], "Rows are true classes; columns are predicted classes")
                deck.table(slide, ["True \\ predicted", *labels],
                           [[labels[i], *matrix["matrix"][i][:8]] for i in range(len(labels))],
                           Inches(0.6), Inches(1.7), Inches(12.1), Inches(4.8), 11)
        if result.get("eda"):
            eda = result["eda"]
            slide = deck.slide("Exploratory statistics", eda["note"])
            deck.table(slide, eda["statistics"]["columns"], eda["statistics"]["rows"],
                       Inches(0.6), Inches(1.7), Inches(12.1), Inches(4.8), 10)
            corr = eda["correlation"]
            if corr["labels"]:
                labels = corr["labels"][:8]
                slide = deck.slide("Numeric correlation matrix", "First eight numeric columns; associations are not causal")
                deck.table(slide, ["Column", *labels],
                           [[labels[i], *corr["matrix"][i][:len(labels)]] for i in range(len(labels))],
                           Inches(0.6), Inches(1.7), Inches(12.1), Inches(4.8), 10)
    elif task in {"clustering", "segmentation"}:
        segments = result["segments"]
        label_key = "segment" if task == "segmentation" else "cluster"
        data = CategoryChartData()
        data.categories = [str(s[label_key]) for s in segments]
        data.add_series("Size", [s.get("customers", s.get("size")) for s in segments])
        slide = deck.slide("Segments" if task == "segmentation" else "Groups found", f"{len(segments)} groups")
        deck.chart(slide, XL_CHART_TYPE.COLUMN_CLUSTERED, data, Inches(0.6), Inches(1.6), Inches(5.6), Inches(5.2), legend=False)
        if task == "segmentation":
            deck.table(slide, ["Segment", "Customers", "Revenue share", "Avg spend"], [[s["segment"], s["customers"], pct(s["revenue_share"]), s["avg_monetary"]] for s in segments], Inches(6.5), Inches(1.8), Inches(6.2), Inches(3), 12)
        else:
            deck.table(slide, ["Group", "Rows", "Share", "What sets it apart"], [[s["cluster"], s["size"], pct(s["share"]), "; ".join(s["traits"][:2])] for s in segments], Inches(6.5), Inches(1.8), Inches(6.2), Inches(3.4), 11)
    elif task == "anomaly":
        slide = deck.slide("Most unusual rows", f"{result['anomalies']:,} flagged ({pct(result['rate'], 1)})")
        deck.table(slide, ["Row", "Score", "Why it is unusual"], [[r[0], r[1], clip(r[2], 110)] for r in result["table"]["rows"][:10]], Inches(0.6), Inches(1.7), Inches(12.1), Inches(4.8), 11)

    slide = deck.slide("Model performance", f"{result.get('model', '')} · {result.get('rows_used', 0):,} rows")
    deck.table(slide, ["Metric", "Value"], metric_rows(run) or [["n/a", "n/a"]], Inches(0.6), Inches(1.7), Inches(4.6), Inches(3.2), 13)
    if result.get("candidates"):
        cols = ["Model tried", "Score" if task != "forecast" else "RMSE"]
        rows = [[c["model"], c.get("cv_score", c.get("rmse"))] for c in result["candidates"]]
        deck.table(slide, cols, rows, Inches(0.6), Inches(5.1), Inches(4.6), Inches(1.6), 11)
    if result.get("importance"):
        top = result["importance"][:8]
        data = CategoryChartData()
        data.categories = [clip(i["feature"], 24) for i in reversed(top)]
        data.add_series("Share of impact", [i["share"] for i in reversed(top)])
        deck.text(slide, "What drives the result (feature importance)", Inches(5.6), Inches(1.6), Inches(7), Inches(0.4), 15, True, NAVY)
        deck.chart(slide, XL_CHART_TYPE.BAR_CLUSTERED, data, Inches(5.6), Inches(2.0), Inches(7.1), Inches(4.8), legend=False, number_format='0%')
    elif task == "forecast" and result["backtest"]["actual"]:
        bt = result["backtest"]
        data = CategoryChartData()
        data.categories = bt["dates"]
        data.add_series("Actual", bt["actual"]); data.add_series("Back-test forecast", bt["predicted"])
        deck.text(slide, "Back-test: model vs what really happened", Inches(5.6), Inches(1.6), Inches(7), Inches(0.4), 15, True, NAVY)
        deck.chart(slide, XL_CHART_TYPE.LINE_MARKERS, data, Inches(5.6), Inches(2.0), Inches(7.1), Inches(4.8))

    slide = deck.slide("Recommendations")
    deck.text(slide, "Recommended actions", Inches(0.6), Inches(1.4), Inches(6), Inches(0.4), 18, True, TERRACOTTA)
    deck.bullets(slide, narrative.get("recommendations", []), Inches(0.6), Inches(1.9), Inches(6.2), Inches(4.6), 15)
    deck.text(slide, "Why the numbers moved", Inches(7.1), Inches(1.4), Inches(5.6), Inches(0.4), 18, True, NAVY)
    deck.bullets(slide, narrative.get("drivers", []), Inches(7.1), Inches(1.9), Inches(5.6), Inches(2.6), 14)
    if narrative.get("caveats"):
        deck.text(slide, "Limits of this analysis", Inches(7.1), Inches(4.5), Inches(5.6), Inches(0.4), 16, True, GREY)
        deck.bullets(slide, narrative["caveats"], Inches(7.1), Inches(4.95), Inches(5.6), Inches(1.9), 12)
    src = narrative.get("source")
    deck.text(slide, "Narrative written by " + ("AI from aggregate results only" if src == "ai" else "fixed rules from the model results") + ". Review before acting.",
              Inches(0.6), Inches(6.85), Inches(12), Inches(0.4), 11, False, GREY)
    out = io.BytesIO()
    deck.prs.save(out)
    return out.getvalue()


# ------------------------------------------------------------------------------------------------ PDF
def _pdf_table(columns: Sequence[str], rows: Sequence[Sequence[Any]], widths: Optional[Sequence[float]] = None) -> Table:
    data = [[clip(c, 28) for c in columns]] + [[clip(fmt(v) if isinstance(v, float) else v, 46) for v in row] for row in rows[:20]]
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3A5F")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                               ("FONTSIZE", (0, 0), (-1, -1), 8), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D8CFC4")),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4EFE9")]), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return table


def _pdf_forecast_chart(result: Mapping[str, Any]) -> Drawing:
    history, forecast = result["history"], result["forecast"]
    shown = min(len(history["values"]), 36)
    actual = [(i, v) for i, v in enumerate(history["values"][-shown:])]
    predicted = [(shown - 1, history["values"][-1])] + [(shown + i, v) for i, v in enumerate(forecast["values"])]
    drawing = Drawing(700, 250)
    plot = LinePlot()
    plot.x, plot.y, plot.width, plot.height = 50, 30, 620, 190
    plot.data = [actual, predicted]
    plot.lines[0].strokeColor, plot.lines[1].strokeColor = colors.HexColor("#1F3A5F"), colors.HexColor("#B54834")
    plot.lines[0].strokeWidth = plot.lines[1].strokeWidth = 1.6
    plot.xValueAxis.labelTextFormat = "%d"
    plot.xValueAxis.visibleGrid = False
    drawing.add(plot)
    drawing.add(String(50, 232, f"{result['target']}: history (navy) and forecast (terracotta), by {result.get('period_name', 'period')}", fontSize=9))
    return drawing


def _pdf_importance(result: Mapping[str, Any]) -> Drawing:
    top = list(reversed(result["importance"][:8]))
    drawing = Drawing(700, 200)
    chart = HorizontalBarChart()
    chart.x, chart.y, chart.width, chart.height = 190, 15, 470, 170
    chart.data = [[i["share"] or 0 for i in top]]
    chart.categoryAxis.categoryNames = [clip(i["feature"], 28) for i in top]
    chart.categoryAxis.labels.fontSize = 8
    chart.valueAxis.valueMin = 0
    chart.valueAxis.labelTextFormat = lambda v: f"{v * 100:.0f}%"
    chart.bars[0].fillColor = colors.HexColor("#B54834")
    drawing.add(chart)
    return drawing


def build_pdf(run: Mapping[str, Any]) -> bytes:
    result, narrative, quality = run["result"], run["narrative"], run.get("data_quality", {})
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], textColor=colors.HexColor("#1F3A5F"), fontSize=20)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], textColor=colors.HexColor("#B54834"), fontSize=13)
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=10, leading=14)
    small = ParagraphStyle("small", parent=body, fontSize=8, textColor=colors.HexColor("#6B7280"))
    story: list[Any] = [Paragraph(escape(run["name"]), h1),
                        Paragraph(f"{TASK_LABEL[result['task']]} · {escape(run.get('filename') or 'uploaded data')} · "
                                  f"{datetime.fromtimestamp(run['created'], timezone.utc).strftime('%d %B %Y')} · model version {run['version']}", small),
                        Spacer(1, 10), Paragraph("Executive summary", h2), Paragraph(escape(narrative["summary"]), body), Spacer(1, 6)]
    story.append(_pdf_table([k["label"] for k in run["kpis"][:6]], [[k["value"] for k in run["kpis"][:6]]]))
    story += [Paragraph("Data quality", h2),
              _pdf_table(["Rows", "Columns", "Missing %", "Duplicates", "Issues at upload"],
                         [[f"{quality.get('rows', 0):,}", quality.get("columns", 0), quality.get("missing_pct", 0), quality.get("duplicate_rows", 0), quality.get("issues_found", 0)]])]
    if quality.get("clean_steps"):
        story += [Paragraph("Cleaning changes", h2)] + [
            Paragraph("• " + escape(step), body) for step in quality["clean_steps"]
        ]
    if result["task"] == "forecast":
        story += [Paragraph("Forecast", h2), _pdf_forecast_chart(result),
                  _pdf_table(["Period", "Forecast", "Lower 95%", "Upper 95%"], [[result["forecast"]["dates"][i], result["forecast"]["values"][i], result["forecast"]["lower"][i], result["forecast"]["upper"][i]] for i in range(len(result["forecast"]["dates"]))])]
    story += [Paragraph("Model performance", h2), _pdf_table(["Metric", "Value"], metric_rows(run) or [["n/a", "n/a"]], [140, 120])]
    if result.get("confusion_matrix"):
        m = result["confusion_matrix"]
        story += [Spacer(1, 6), Paragraph("Confusion matrix (rows = true, columns = predicted)", small), _pdf_table(["", *m["labels"][:8]], [[m["labels"][i], *m["matrix"][i][:8]] for i in range(min(8, len(m["labels"])))])]
    if comparison_rows(result):
        story += [Paragraph("Model comparison", h2),
                  Paragraph(escape(f"Selected {result['model']} by training cross-validation weighted F1; other metrics use held-out rows."), small),
                  _pdf_table(COMPARISON_COLUMNS, comparison_rows(result))]
        for candidate in result.get("candidates", []):
            m = candidate.get("confusion_matrix")
            if m:
                story += [Paragraph(escape("Confusion matrix: " + candidate["model"]), small),
                          _pdf_table(["", *m["labels"][:8]], [[m["labels"][i], *m["matrix"][i][:8]] for i in range(min(8, len(m["labels"])))])]
    if result.get("eda"):
        eda = result["eda"]
        story += [Paragraph("Exploratory statistics", h2), Paragraph(escape(eda["note"]), small),
                  _pdf_table(eda["statistics"]["columns"], eda["statistics"]["rows"])]
        corr = eda["correlation"]
        if corr["labels"]:
            labels = corr["labels"][:8]
            story += [Paragraph("Numeric correlations (first eight columns)", h2),
                      _pdf_table(["Column", *labels], [[labels[i], *corr["matrix"][i][:len(labels)]]
                                                       for i in range(len(labels))])]
    if result.get("importance"):
        story += [Paragraph("What drives the result", h2), _pdf_importance(result), Paragraph(escape(result.get("importance_method", "")), small)]
    if result["task"] in {"clustering", "segmentation", "anomaly"}:
        story += [Paragraph("Results", h2), _pdf_table(result["table"]["columns"], result["table"]["rows"])]
    story += [Paragraph("Why it moved", h2)] + [Paragraph("• " + escape(d), body) for d in narrative.get("drivers", [])]
    story += [Paragraph("Recommendations", h2)] + [Paragraph("• " + escape(r), body) for r in narrative.get("recommendations", [])]
    if narrative.get("caveats"):
        story += [Paragraph("Limits", h2)] + [Paragraph("• " + escape(c), body) for c in narrative["caveats"]]
    story.append(Paragraph("Narrative written by " + ("AI from aggregate results only" if narrative.get("source") == "ai" else "fixed rules") + ". Review before acting.", small))
    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36, title=run["name"]).build(story)
    return out.getvalue()


# ------------------------------------------------------------------------------------------------ Excel / CSV
def _literal(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def build_xlsx(run: Mapping[str, Any]) -> bytes:
    result, narrative, quality = run["result"], run["narrative"], run.get("data_quality", {})
    book = Workbook()
    head = PatternFill("solid", fgColor="1F3A5F")

    def sheet(name: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]):
        ws = book.create_sheet(name)
        ws.append([_literal(column) for column in columns])
        for cell in ws[1]:
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), head
        for row in rows:
            ws.append([_literal(v) for v in row])
        for index, column in enumerate(columns, start=1):
            width = max([len(str(column))] + [len(str(r[index - 1])) for r in rows[:100] if index - 1 < len(r)])
            ws.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 10), 60)
        ws.freeze_panes = "A2"
        return ws

    summary = book.active
    summary.title = "Summary"
    summary["A1"], summary["A1"].font = run["name"], Font(bold=True, size=16, color="1F3A5F")
    summary["A2"] = f"{TASK_LABEL[result['task']]} · model {result.get('model', '')} · version {run['version']}"
    summary["A4"], summary["A4"].font = "Executive summary", Font(bold=True)
    summary["A5"] = narrative["summary"]
    summary["A5"].alignment = Alignment(wrap_text=True, vertical="top")
    summary.merge_cells("A5:F9")
    for position, item in enumerate(run["kpis"], start=11):
        summary.cell(position, 1, item["label"]).font = Font(bold=True)
        summary.cell(position, 2, item["value"])
    summary.column_dimensions["A"].width = 32
    summary.column_dimensions["B"].width = 22
    for cell in summary["A"] + summary["B"]:
        if isinstance(cell.value, str):
            cell.data_type = "s"
    sheet("Metrics", ["Metric", "Value"], metric_rows(run))
    if result.get("importance"):
        ws = sheet("Importance", ["Feature", "Importance", "Share"], [[i["feature"], i["importance"], i["share"]] for i in result["importance"]])
        chart = BarChart(); chart.type, chart.title, chart.legend = "bar", "Feature importance (share)", None
        chart.add_data(Reference(ws, min_col=3, min_row=1, max_row=len(result["importance"]) + 1), titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=len(result["importance"]) + 1))
        ws.add_chart(chart, "E2")
    if result["task"] == "forecast":
        ws = sheet("Forecast", result["table"]["columns"], result["table"]["rows"])
        chart = LineChart(); chart.title, chart.height, chart.width = f"{result['target']}: actual and forecast", 9, 20
        chart.add_data(Reference(ws, min_col=2, max_col=5, min_row=1, max_row=len(result["table"]["rows"]) + 1), titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=len(result["table"]["rows"]) + 1))
        ws.add_chart(chart, "H2")
    else:
        sheet("Results", result["table"]["columns"], result["table"]["rows"])
    if result.get("confusion_matrix"):
        m = result["confusion_matrix"]
        sheet("Confusion matrix", ["true \\ predicted", *m["labels"]], [[m["labels"][i], *m["matrix"][i]] for i in range(len(m["labels"]))])
    if comparison_rows(result):
        sheet("Model comparison", COMPARISON_COLUMNS, comparison_rows(result))
        for index, candidate in enumerate(result.get("candidates", []), 1):
            matrix = candidate.get("confusion_matrix")
            if matrix:
                sheet(f"Model {index} matrix", ["true \\ predicted", *matrix["labels"]],
                      [[matrix["labels"][i], *matrix["matrix"][i]] for i in range(len(matrix["labels"]))])
    if result.get("eda"):
        eda = result["eda"]
        sheet("Descriptive statistics", eda["statistics"]["columns"], eda["statistics"]["rows"])
        corr = eda["correlation"]
        if corr["labels"]:
            sheet("Correlation", ["Column", *corr["labels"]],
                  [[corr["labels"][i], *row] for i, row in enumerate(corr["matrix"])])
    sheet("Data quality", ["Check", "Value"], [["Rows", quality.get("rows")], ["Columns", quality.get("columns")], ["Missing cells", quality.get("missing_cells")],
                                               ["Missing %", quality.get("missing_pct")], ["Duplicate rows", quality.get("duplicate_rows")], ["Issues found at upload", quality.get("issues_found")]]
          + [[f"Missing: {m['column']}", f"{m['missing_pct']}%"] for m in quality.get("most_missing", [])]
          + [["Original duplicate rows", quality.get("original_duplicate_rows", 0)]]
          + [[f"Original missing: {m['column']}", m["count"]] for m in quality.get("original_missing", [])]
          + [["Cleaning step", step] for step in quality.get("clean_steps", [])])
    sheet("Insights", ["Type", "Text"], [["Summary", narrative["summary"]]] + [["Driver", d] for d in narrative.get("drivers", [])]
          + [["Recommendation", r] for r in narrative.get("recommendations", [])] + [["Caveat", c] for c in narrative.get("caveats", [])])
    out = io.BytesIO()
    book.save(out)
    book.close()
    return out.getvalue()


def build_csv(run: Mapping[str, Any]) -> bytes:
    result, quality = run["result"], run.get("data_quality", {})
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Model comparison"])
    writer.writerow(COMPARISON_COLUMNS)
    for row in comparison_rows(result):
        writer.writerow([f"{row[0]} (selected)" if result.get("model") == row[0] else row[0], *row[1:]])
    writer.writerow([])
    writer.writerow(["Held-out prediction sample (up to 500 rows)"])
    table = result["table"]
    writer.writerow(table["columns"])
    for row in table["rows"]:
        writer.writerow([safe_text(v) if isinstance(v, str) else ("" if v is None else v) for v in row])
    if result.get("confusion_matrix"):
        writer.writerow([])
        writer.writerow(["Confusion matrix"])
        for candidate in result.get("candidates", []):
            matrix = candidate.get("confusion_matrix")
            if not matrix:
                continue
            writer.writerow([candidate["model"]])
            writer.writerow(["Actual \\ Predicted", *matrix["labels"]])
            for label, values in zip(matrix["labels"], matrix["matrix"]):
                writer.writerow([label, *values])
    if result.get("eda"):
        writer.writerow([])
        writer.writerow(["Descriptive statistics"])
        writer.writerow(result["eda"]["statistics"]["columns"])
        writer.writerows(result["eda"]["statistics"]["rows"])
        corr = result["eda"]["correlation"]
        if corr["labels"]:
            writer.writerow([])
            writer.writerow(["Numeric correlation matrix"])
            writer.writerow(["Column", *corr["labels"]])
            for label, row in zip(corr["labels"], corr["matrix"]):
                writer.writerow([label, *row])
    writer.writerow([])
    writer.writerow(["Data quality"])
    writer.writerow(["Rows analysed", quality.get("rows", "")])
    writer.writerow(["Original duplicate rows", quality.get("original_duplicate_rows", 0)])
    for item in quality.get("original_missing", []):
        writer.writerow([f"Originally missing: {item['column']}", item["count"]])
    for step in quality.get("clean_steps", []):
        writer.writerow(["Cleaning step", safe_text(step)])
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def build_python(run: Mapping[str, Any]) -> bytes:
    params = run.get("params", {})
    if run["result"]["task"] != "classification" or params.get("engine") == "deep":
        raise ValueError("Python export is available for classic classification runs.")
    settings = {key: value for key, value in params.items() if key != "story_id"}
    script = f'''"""Re-run a Sage classification analysis on an already-cleaned CSV or Excel file.

Run from the Sage project directory with PYTHONPATH=. and the project environment.
Supply the cleaned dataset and an output directory as arguments.
"""
import json
import sys
import time
from pathlib import Path

import data_story
import predictive
import predictive_export
import predictive_insights

PARAMS = json.loads({json.dumps(json.dumps(settings))})
TYPES = json.loads({json.dumps(json.dumps(run.get("types", {})))})

def main():
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python analysis.py CLEANED_DATASET OUTPUT_DIRECTORY")
    source, output_dir = Path(sys.argv[1]), Path(sys.argv[2])
    raw, _ = data_story.read_upload(source.name, source.read_bytes())
    frame = data_story.typed_frame(raw, TYPES).drop(columns=[data_story.FLAG_COLUMN], errors="ignore")
    result = predictive.run_task(frame, PARAMS)["result"]
    report = {{"name": "classification", "version": 1, "created": time.time(),
              "filename": source.name, "result": result,
              "narrative": predictive_insights.narrate(result),
              "kpis": predictive_insights.kpis(result, frame),
              "data_quality": predictive_insights.data_quality(frame, {{"cleaned": True}})}}
    output_dir.mkdir(parents=True, exist_ok=True)
    for kind in ("csv", "xlsx", "pptx", "pdf"):
        content, _, filename = predictive_export.export_run(report, kind)
        (output_dir / filename).write_bytes(content)
        print(output_dir / filename)
    print("For research only: independently validate before any clinical use.")

if __name__ == "__main__":
    main()
'''
    return script.encode("utf-8")


def export_run(run: Mapping[str, Any], kind: str) -> tuple[bytes, str, str]:
    builders = {"pptx": build_pptx, "pdf": build_pdf, "xlsx": build_xlsx, "csv": build_csv, "py": build_python}
    if kind not in builders:
        raise ValueError("Choose pptx, pdf, xlsx, csv or py.")
    stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in run["name"])[:60].strip("_") or "predictive_report"
    return builders[kind](run), FORMATS[kind], f"{stem}_v{run['version']}.{kind}"
