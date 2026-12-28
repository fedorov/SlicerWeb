// DICOM files opened with the Load buttons go through Slicer's DICOM plugins: series are told apart,
// what is not DICOM or cannot be loaded does not get in the way of the rest, and a plugin of an
// extension takes part. Without a network (no pydicom) the files are read as one volume, and the
// user is told. The data is made here.
// Usage: node tests/dicom-plugins.mjs [url]
import { chromium } from "playwright-core";

const base = process.argv[2] ?? "http://localhost:5173/";
const fail = [];
const check = (name, ok, detail = "") => {
  console.log(`${ok ? "ok  " : "FAIL"} ${name}${detail !== "" ? ` (${detail})` : ""}`);
  if (!ok) fail.push(name);
};

// ------------------------------------------------------------------ DICOM files (explicit VR, little endian)
const LONG = new Set(["OB", "OW", "SQ", "UN", "UT"]);
function element(tag, vr, value) {
  let data = value;
  if (vr === "US") { data = Buffer.alloc(2); data.writeUInt16LE(value); }
  else if (vr === "UL") { data = Buffer.alloc(4); data.writeUInt32LE(value); }
  else if (!Buffer.isBuffer(value)) data = Buffer.from(String(value), "latin1");
  if (data.length % 2) data = Buffer.concat([data, Buffer.from(vr === "UI" || vr === "OB" ? "\0" : " ")]);
  const head = Buffer.alloc(LONG.has(vr) ? 12 : 8);
  head.writeUInt16LE(parseInt(tag.slice(0, 4), 16), 0);
  head.writeUInt16LE(parseInt(tag.slice(4), 16), 2);
  head.write(vr, 4, "latin1");
  if (LONG.has(vr)) head.writeUInt32LE(data.length, 8); else head.writeUInt16LE(data.length, 6);
  return Buffer.concat([head, data]);
}
function dicomFile(sopClass, elements) {
  const uid = elements["00080018"][1];
  const meta = Buffer.concat([element("00020001", "OB", Buffer.from([0, 1])), element("00020002", "UI", sopClass),
    element("00020003", "UI", uid), element("00020010", "UI", "1.2.840.10008.1.2.1"), element("00020012", "UI", "1.2.3.4")]);
  const body = Object.entries({ "00080016": ["UI", sopClass], ...elements })
    .sort(([a], [b]) => (a < b ? -1 : 1)).map(([tag, [vr, value]]) => element(tag, vr, value));
  return Buffer.concat([Buffer.alloc(128), Buffer.from("DICM"), element("00020000", "UL", meta.length), meta, ...body]);
}
const ROOT = "1.2.826.0.1.3680043.8.498";
const CT = "1.2.840.10008.5.1.4.1.1.2", US_MULTIFRAME = "1.2.840.10008.5.1.4.1.1.3.1";
const general = (series, instance, modality, description) => ({
  "00080018": ["UI", `${ROOT}.${series}.${instance}`], "00080020": ["DA", "20200102"], "00080060": ["CS", modality],
  "0008103E": ["LO", description], "00100010": ["PN", "Test^Patient"], "00100020": ["LO", "P1"],
  "0020000D": ["UI", `${ROOT}.1`], "0020000E": ["UI", `${ROOT}.${series}`], "00200011": ["IS", series],
  "00200013": ["IS", instance],
});
const pixels = (rows, columns, bits) => ({
  "00280002": ["US", 1], "00280004": ["CS", "MONOCHROME2"], "00280010": ["US", rows], "00280011": ["US", columns],
  "00280100": ["US", bits], "00280101": ["US", bits], "00280102": ["US", bits - 1], "00280103": ["US", 0],
});
/** A slice of 8 x 8 pixels whose values are all *value*. */
function slice(series, number, value, description = `CT ${series}`) {
  const data = Buffer.alloc(8 * 8 * 2);
  for (let i = 0; i < 64; i++) data.writeUInt16LE(value, i * 2);
  return dicomFile(CT, { ...general(series, number + 1, "CT", description), ...pixels(8, 8, 16),
    "00180050": ["DS", "3"], "00200032": ["DS", `-10\\-20\\${number * 3}`], "00200037": ["DS", "1\\0\\0\\0\\1\\0"],
    "00200052": ["UI", `${ROOT}.2`], "00280030": ["DS", "0.5\\0.5"], "00281052": ["DS", "0"], "00281053": ["DS", "1"],
    "7FE00010": ["OW", data] });
}
const file = (name, buffer) => ({ name, mimeType: "application/octet-stream", buffer });
/** The files of a series, given in the reverse of their order in space. */
const series = (uid, count, valueOf, name = (i) => `s${uid}_${i}.dcm`, skip = []) =>
  Array.from({ length: count }, (_, i) => i).filter((i) => !skip.includes(i)).reverse()
    .map((i) => file(name(i), slice(uid, i, valueOf(i))));
const withoutImage = (uid, sopClass, modality, name) => file(name, dicomFile(sopClass, general(uid, 1, modality, "")));
const ultrasound = file("cine.dcm", dicomFile(US_MULTIFRAME, { ...general(60, 1, "US", "Cine"), ...pixels(16, 16, 8),
  "00280008": ["IS", 5], "00181063": ["DS", "40"], "7FE00010": ["OB", Buffer.from(Array.from({ length: 16 * 16 * 5 }, (_, i) => i >> 8))] }));

// ------------------------------------------------------------------ the page
const browser = await chromium.launch({ channel: "chrome", headless: true, args: ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"] });
async function open(block) {
  const context = await browser.newContext({ viewport: { width: 1200, height: 800 } });
  if (block) await context.route(block, (route) => route.abort());
  const page = await context.newPage();
  page.on("pageerror", (e) => console.log("[pageerror] " + e));
  page.on("dialog", (dialog) => dialog.accept());
  await page.goto(base + "?sample=");
  await page.waitForFunction(() => window.slicerWeb?.store?.status === "ready", null, { timeout: 300000 });
  const python = (code, mode) => page.evaluate(([c, m]) => window.slicerWeb.bridge.evalPython(c, m), [code, mode]);
  const json = async (expression) => {
    const text = await python(`__import__("json").dumps(${expression})`, "eval");
    return JSON.parse(text.startsWith("'") ? text.slice(1, -1).replace(/\\\\/g, "\\").replace(/\\'/g, "'") : text);
  };
  await python(`
import os, slicer, vtk
from vtk.util.numpy_support import vtk_to_numpy
messages = []
def _record(text, detailedText="", **kwargs):
    messages.append(detailedText)
slicer.util.messageBox = _record
def volumes():
    return [dict(name=n.GetName(), dim=n.GetImageData().GetDimensions(), spacing=[round(s, 3) for s in n.GetSpacing()],
                 slices=[int(v) for v in vtk_to_numpy(n.GetImageData().GetPointData().GetScalars()).reshape(n.GetImageData().GetDimensions()[2], -1)[:, 0]],
                 transform=n.GetTransformNodeID() is not None)
            for n in slicer.util.getNodesByClass("vtkMRMLScalarVolumeNode") if n.GetImageData()]
`);
  /** Load files through the page, and wait for the loading to end. */
  const load = async (files) => {
    await python("slicer.mrmlScene.Clear(0); messages.clear()");
    const error = await page.evaluate(async (contents) => {
      const given = contents.map(({ name, data }) => new File([Uint8Array.from(atob(data), (c) => c.charCodeAt(0))], name));
      const paths = await window.slicerWeb.writeFiles(given);
      try { await window.slicerWeb.bridge.callYielding("loadFiles", [paths]); return ""; } catch (e) { return String(e); }
    }, files.map(({ name, buffer }) => ({ name, data: buffer.toString("base64") })));
    return { error, volumes: await json("volumes()"), messages: (await json("messages")).join("\n") };
  };
  return { page, python, json, load, context };
}

const { page, python, json, load, context } = await open();
check("pydicom is not there until a DICOM file is opened", !(await json("bool(__import__('importlib.util').util.find_spec('pydicom'))")));

// one series: slices in the order of space, whatever the order and names of the files
let r = await load(series(10, 6, (i) => i * 10));
check("a series is one volume", r.volumes.length === 1 && !r.error, r.error || r.volumes.map((v) => v.name).join());
check("its slices are in order", String(r.volumes[0]?.slices) === "0,10,20,30,40,50", r.volumes[0]?.slices);
check("its spacing is that of the files", String(r.volumes[0]?.spacing) === "0.5,0.5,3", r.volumes[0]?.spacing);
check("nothing is said of a loading that went well", r.messages === "", r.messages);
check("the plugins of Slicer are registered", (await json("list(slicer.modules.dicomPlugins)")).includes("DICOMScalarVolumePlugin"));
check("the tree has the patient and the study", await python(`
sh = slicer.mrmlScene.GetSubjectHierarchyNode()
ids = vtk.vtkIdList(); sh.GetItemChildren(sh.GetSceneItemID(), ids, True)
levels = [sh.GetItemLevel(ids.GetId(i)) for i in range(ids.GetNumberOfIds())]
`).then(() => json("levels")).then((l) => l.includes("Patient") && l.includes("Study")));

// two series and files that are not DICOM, as in the folder of a disc
r = await load([...series(20, 4, () => 1), ...series(21, 5, () => 2), file("README", Buffer.from("read me")), file("LICENSE", Buffer.from("x"))]);
check("two series are two volumes", r.volumes.map((v) => v.dim[2]).sort().join() === "4,5", r.volumes.map((v) => v.dim).join(" | "));
check("a README beside them is no error", r.messages === "" && !r.error, r.messages || r.error);

r = await load(series(22, 4, (i) => i, (i) => `${ROOT}.22.${i}`));
check("files named by their UIDs are one volume", r.volumes.length === 1 && r.volumes[0].dim[2] === 4, r.volumes.map((v) => v.dim).join(" | "));

r = await load(series(23, 6, (i) => i, undefined, [3]));
check("a missing slice is told of", /not equally spaced/.test(r.messages), r.messages.slice(0, 80));
check("and the volume is corrected for it", r.volumes[0]?.transform === true);

r = await load([...series(24, 4, (i) => i), withoutImage(25, "1.2.840.10008.5.1.4.1.1.481.3", "RTSTRUCT", "rt.dcm")]);
check("a series loads beside one that cannot", r.volumes.length === 1 && /RTSTRUCT.*SlicerRT/.test(r.messages), r.messages);

r = await load([...series(26, 4, (i) => i), withoutImage(27, "1.2.840.10008.5.1.4.1.1.66.4", "SEG", "seg.dcm")]);
check("a segmentation says why it is not loaded", r.volumes.length === 1 && /dcmqi/.test(r.messages), r.messages);

r = await load([ultrasound]);
check("a cine image is a sequence", (await json(`[n.GetNumberOfDataNodes() for n in slicer.util.getNodesByClass("vtkMRMLSequenceNode")]`)).join() === "5" && !r.messages,
  r.messages || r.error);

r = await load([file("notes", Buffer.from("not DICOM at all"))]);
check("a file that is not DICOM is not taken for one", r.volumes.length === 0 && r.messages !== "", r.messages.slice(0, 80));

// what is written for the desktop: DICOMUtils with a database of its own
await python(`
from DICOMLib import DICOMUtils
database = slicer.dicomDatabase
folder = os.path.dirname(slicer.dicomDatabase.filesForSeries("${ROOT}.20")[0])
slicer.mrmlScene.Clear(0)
with DICOMUtils.TemporaryDICOMDatabase() as db:
    imported = DICOMUtils.importDicom(folder, db)
    patients = len(db.patients())
    loaded = DICOMUtils.loadSeriesByUID(["${ROOT}.21"])
restored = slicer.dicomDatabase.isOpen and len(slicer.dicomDatabase.filesForSeries("${ROOT}.20"))
`);
check("importDicom and loadSeriesByUID work in a temporary database", await json("bool(imported) and patients == 1 and len(volumes()) == 1 and volumes()[0]['dim'][2] == 5"),
  await python("(imported, patients, loaded, restored)", "eval"));
check("the database of before is back", (await json("restored")) === 4, await json("restored"));

// a plugin of an extension: a file beside its modules
await python(`
os.makedirs("/data/extension", exist_ok=True)
with open("/data/extension/MyDICOMPlugin.py", "w") as f:
    f.write('''
import slicer
from DICOMLib import DICOMPlugin, DICOMLoadable
class MyDICOMPluginClass(DICOMPlugin):
    def __init__(self):
        super().__init__()
        self.loadType = "My type"
        self.tags["modality"] = "0008,0060"
    def examineForImport(self, fileLists):
        loadables = []
        for files in fileLists:
            if slicer.dicomDatabase.fileValue(files[0], self.tags["modality"]) == "OT":
                loadable = DICOMLoadable()
                loadable.files, loadable.name, loadable.selected, loadable.confidence = files, "mine", True, 1.0
                loadables.append(loadable)
        return loadables
    def load(self, loadable):
        return slicer.mrmlScene.AddNewNodeByClass("vtkMRMLTextNode", loadable.name)
class MyDICOMPlugin:
    def __init__(self, parent):
        parent.title = "My plugin"
        slicer.modules.dicomPlugins["MyDICOMPlugin"] = MyDICOMPluginClass
''')
slicer.app.moduleManager().addModulePath("/data/extension")
`);
const other = withoutImage(30, "1.2.840.10008.5.1.4.1.1.7", "OT", "other.dcm");
r = await load([other]);
check("a plugin of an extension loads its kind of file", (await json(`len(slicer.util.getNodesByClass("vtkMRMLTextNode"))`)) === 1 && !r.messages, r.messages || r.error);
await python(`
import qt
settings = qt.QSettings()
settings.beginWriteArray("DICOM/disabledPlugins")
settings.setArrayIndex(0)
settings.setValue("MyDICOMPlugin", False)
settings.endArray()
settings.setValue("DICOM/disabledPlugins/size", 1)
`);
r = await load([other]);
check("a plugin disabled in the settings is not asked", (await json(`len(slicer.util.getNodesByClass("vtkMRMLTextNode"))`)) === 0, r.messages);
await python(`qt.QSettings().remove("DICOM/disabledPlugins")`);

// the button of the Data panel
await python("slicer.mrmlScene.Clear(0)");
const input = page.locator("input[type=file][multiple]").first();
if (await input.count()) {
  await input.setInputFiles(series(40, 4, (i) => i));
  await page.waitForFunction(async () => (await window.slicerWeb.bridge.evalPython("len(volumes())", "eval")) === "1", null, { timeout: 60000, polling: 500 })
    .then(() => check("the Load button loads a series", true), () => check("the Load button loads a series", false));
} else {
  check("the page has a button for files", false);
}
await context.close();

// no network: pydicom cannot be installed
const offline = await open(/pydicom|pypi\.org|pythonhosted\.org/);
r = await offline.load(series(50, 4, (i) => i));
check("without pydicom the files are one volume", r.volumes.length === 1 && r.volumes[0].dim[2] === 4 && !r.error, r.error || r.volumes.map((v) => v.dim).join());
check("and the user is told", /pydicom/.test(r.messages), r.messages.slice(0, 80));
await browser.close();
console.log(fail.length ? `${fail.length} failed: ${fail.join("; ")}` : "all passed");
process.exit(fail.length ? 1 : 0);
