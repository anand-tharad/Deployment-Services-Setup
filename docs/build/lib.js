// Small helpers on top of docx-js so the content file reads like a document.
const fs = require("fs");
const path = require("path");
const d = require("docx");

const W = 9026; // A4 width minus 1" margins, in DXA
const BODY = { ascii: "Calibri", hAnsi: "Calibri", cs: "Nirmala UI", eastAsia: "Calibri" };
const MONO = { ascii: "Consolas", hAnsi: "Consolas", cs: "Nirmala UI", eastAsia: "Consolas" };
const ROOT = path.resolve(__dirname, "..");

// Inline markup: **bold**, `code`, *italic*
function runs(text, base = {}) {
  const out = [];
  for (const part of String(text).split(/(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/)) {
    if (!part) continue;
    if (part.startsWith("**")) out.push(new d.TextRun({ text: part.slice(2, -2), bold: true, font: BODY, ...base }));
    else if (part.startsWith("`")) out.push(new d.TextRun({ text: part.slice(1, -1), font: MONO, size: 19, color: "1F4E79", ...base }));
    else if (part.startsWith("*")) out.push(new d.TextRun({ text: part.slice(1, -1), italics: true, font: BODY, ...base }));
    else out.push(new d.TextRun({ text: part, font: BODY, ...base }));
  }
  return out;
}

const H1 = (t) => new d.Paragraph({ heading: d.HeadingLevel.HEADING_1, pageBreakBefore: true, children: [new d.TextRun({ text: t, font: BODY })] });
const H1np = (t) => new d.Paragraph({ heading: d.HeadingLevel.HEADING_1, children: [new d.TextRun({ text: t, font: BODY })] });
const H2 = (t) => new d.Paragraph({ heading: d.HeadingLevel.HEADING_2, children: [new d.TextRun({ text: t, font: BODY })] });
const H3 = (t) => new d.Paragraph({ heading: d.HeadingLevel.HEADING_3, children: [new d.TextRun({ text: t, font: BODY })] });
const P = (t, opts = {}) => new d.Paragraph({ children: runs(t), spacing: { after: 120 }, ...opts });

let listInstance = 0;
const bullets = (items) => items.map((t) => new d.Paragraph({ children: runs(t), numbering: { reference: "bullets", level: 0 }, spacing: { after: 60 } }));
const steps = (items) => {
  const inst = ++listInstance;
  return items.map((t) => new d.Paragraph({ children: runs(t), numbering: { reference: "steps", level: 0, instance: inst }, spacing: { after: 60 } }));
};

const thin = { style: d.BorderStyle.SINGLE, size: 4, color: "C9D1DB" };
const borders = { top: thin, bottom: thin, left: thin, right: thin };

function cell(content, width, opts = {}) {
  const paras = (Array.isArray(content) ? content : [content]).map((c) =>
    c instanceof d.Paragraph ? c : new d.Paragraph({ children: runs(c, opts.bold ? { bold: true } : {}), spacing: { after: 40 } }));
  return new d.TableCell({
    children: paras, width: { size: width, type: d.WidthType.DXA }, borders,
    margins: { top: 60, bottom: 60, left: 100, right: 100 },
    shading: opts.fill ? { fill: opts.fill, type: d.ShadingType.CLEAR, color: "auto" } : undefined,
  });
}

function table(headers, rows, widths) {
  const total = widths.reduce((a, b) => a + b, 0);
  const scale = W / total;
  const ws = widths.map((w) => Math.round(w * scale));
  ws[ws.length - 1] += W - ws.reduce((a, b) => a + b, 0);
  return new d.Table({
    width: { size: W, type: d.WidthType.DXA }, columnWidths: ws,
    rows: [
      new d.TableRow({ tableHeader: true, children: headers.map((h, i) => cell(h, ws[i], { bold: true, fill: "DCE6F2" })) }),
      ...rows.map((r) => new d.TableRow({ children: r.map((c, i) => cell(c, ws[i])) })),
    ],
  });
}

function code(text, label) {
  const lines = String(text).replace(/\r/g, "").replace(/\s+$/, "").split("\n");
  const paras = lines.map((ln) => new d.Paragraph({
    children: [new d.TextRun({ text: ln.length ? ln : " ", font: MONO, size: 16 })], spacing: { after: 0, line: 240 },
  }));
  const out = [];
  if (label) out.push(new d.Paragraph({ children: [new d.TextRun({ text: label, font: BODY, size: 18, color: "5B6573", italics: true })], spacing: { before: 60, after: 40 }, keepNext: true }));
  out.push(new d.Table({
    width: { size: W, type: d.WidthType.DXA }, columnWidths: [W],
    rows: [new d.TableRow({ children: [new d.TableCell({
      children: paras, width: { size: W, type: d.WidthType.DXA }, borders,
      margins: { top: 80, bottom: 80, left: 120, right: 120 },
      shading: { fill: "F5F7FA", type: d.ShadingType.CLEAR, color: "auto" },
    })] })],
  }));
  out.push(new d.Paragraph({ children: [], spacing: { after: 80 } }));
  return out;
}

const example = (name) => {
  const f = path.join(ROOT, "examples", name);
  return fs.existsSync(f) ? fs.readFileSync(f, "utf8") : `(${name}: not captured yet)`;
};
const exampleJson = (name, label) => code(example(name), label);

function note(text, kind = "info") {
  const color = { info: "3D6FA8", warn: "B44A4A", ok: "3F8A4E" }[kind];
  const fill = { info: "EEF4FB", warn: "FCEEEE", ok: "EDF7EF" }[kind];
  return new d.Paragraph({
    children: runs(text), spacing: { before: 80, after: 160 },
    border: { left: { style: d.BorderStyle.SINGLE, size: 18, color, space: 8 } },
    shading: { fill, type: d.ShadingType.CLEAR, color: "auto" }, indent: { left: 120, right: 120 },
  });
}

let figNo = 0;
function figure(name, caption, widthPx = 600) {
  const svg = fs.readFileSync(path.join(ROOT, "diagrams", `${name}.svg`));
  const png = fs.readFileSync(path.join(ROOT, "diagrams", `${name}.png`));
  const m = /viewBox="0 0 (\d+) (\d+)"/.exec(svg.toString());
  const h = Math.round(widthPx * Number(m[2]) / Number(m[1]));
  figNo += 1;
  return [
    new d.Paragraph({ alignment: d.AlignmentType.CENTER, keepNext: true, spacing: { before: 120, after: 60, line: 240, lineRule: d.LineRuleType.AUTO },
      // PNG (rendered 2x from the SVG): LibreOffice and some Word builds draw embedded SVG wrongly.
      children: [new d.ImageRun({ type: "png", data: png, transformation: { width: widthPx, height: h },
        altText: { title: caption, description: caption, name } })] }),
    new d.Paragraph({ alignment: d.AlignmentType.CENTER, spacing: { after: 200 },
      children: [new d.TextRun({ text: `Figure ${figNo}. ${caption}`, font: BODY, size: 18, italics: true, color: "5B6573" })] }),
  ];
}

module.exports = { d, W, BODY, MONO, ROOT, runs, H1, H1np, H2, H3, P, bullets, steps, table, code, example, exampleJson, note, figure };
