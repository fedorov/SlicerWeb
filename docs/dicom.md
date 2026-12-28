# DICOM: what is there, and the plan

The aim is that DICOM works here as in desktop Slicer, with the desktop's own DICOM plugins run
unmodified. Only what they stand on is replaced: the database (CTK, Qt and DCMTK on the desktop) and
the browser (Qt widgets).

| Step | What | State |
|---|---|---|
| 1 | [The plugins behind the Load buttons](#step-1-the-plugins-behind-the-load-buttons) | written; the core wheel has to be rebuilt |
| 2 | [A database on disk, and a list to open series from](#step-2-a-database-on-disk) | prototype only |
| 3 | [Volumes over time in one series](#step-3-volumes-over-time-in-one-series) | not started |
| 4 | [Segmentations, parametric maps, structured reports](#step-4-segmentations-parametric-maps-structured-reports) | not started; the largest unknown |
| 5 | [DICOMweb](#step-5-dicomweb) | not started |

Steps 2 to 5 do not depend on each other, except that DICOMweb needs the list of step 2. What users
run into today is in [known-issues.md](known-issues.md#dicom-what-the-plugins-cannot-load-here).

## Step 1: the plugins behind the Load buttons

- `python/slicerweb/dicom.py` registers the plugins, those of extensions included, and takes the
  files the user opened through the desktop's steps: into the database, `examineForImport` for each
  series, and what the plugins are surest of is loaded.
- `python/slicerweb/dicom_database.py` is `ctkDICOMDatabase` and `ctkDICOMIndexer` over `sqlite3` and
  pydicom, with the tables of CTK's schema 0.8.1. The database is an ordinary file, `ctkDICOM.sql`,
  in the page's file system, which is in memory. Another file can be opened in its place; step 2
  relies on that.
- pydicom is installed when the first DICOM file is opened. Where it cannot be, the files are read
  as one volume by ITK, with a warning.

`web/tests/dicom-plugins.mjs` tests this in the browser with DICOM files that it makes itself. 300
slices of 512×512 took 1.8 s to load, against 0.8 s without the plugins.

To do before it is merged:

- [ ] Build the core wheel. `scripts/make_wheels.py` now packages `DICOMLib` and the plugins, but
  that has not been run: the tests used a published core wheel with the same files added.
- [ ] Run `dicom-plugins.mjs` with that wheel.
- [ ] Try real scanner data. Everything so far was synthetic.

## Step 2: a database on disk

The user chooses a folder; the database and its files stay there between visits. It uses the
[File System Access API](https://developer.mozilla.org/en-US/docs/Web/API/Window/showDirectoryPicker)
(`showDirectoryPicker`), which gives the page a handle to the folder.

### Design

1. The page keeps the handle in IndexedDB, so that the folder can be offered again at the next visit.
2. Only the database file is copied into memory, and opened there by `ctkDICOMDatabase`.
3. A list of patients, studies and series is shown from it. This is a panel in Vue
   (`web/src/app/modules/`); the desktop's browser cannot be used.
4. Opening a series copies in its files and those of the series it refers to, at the same relative
   paths, so that the database finds them. The plugins run, and the copies are deleted.

Pyodide's `mountNativeFS` is not used: it copies every file of the folder into memory, which a
database of gigabytes does not survive.

There are two modes:

- **Open a desktop database, read-only.** Files that the desktop copied into the database have
  relative paths and can be loaded. Files that it added as links have absolute paths of the
  computer, which mean nothing to the page: they are listed, marked as not available, and can be
  loaded only if the user also gives access to their folder.
- **A folder that SlicerWeb manages.** What is opened is copied in, in the desktop's layout, so that
  desktop Slicer should be able to open it too.

A desktop database is not written to by default. Saving replaces the whole database file, so what
desktop Slicer wrote in the meantime would be lost.

### What a prototype showed

A database with CTK's schema, with 300 unrelated files of 1 MB in its folder: listing the series and
loading one of 10 slices read 11 files (110 KB), the database and the slices. The series loaded
correctly through the plugins. A change written back left the database intact (`integrity_check`).

The prototype used the browser's private storage, whose handles have the same interface, in place of
a folder on disk. Not tried yet:

- [ ] the folder picker itself, and permission at a later visit
- [ ] a database made by desktop Slicer, and a large one
- [ ] opening in desktop Slicer a database that was written here
- [ ] a database that desktop Slicer has open (SQLite's journal files beside it)

### Limits of the browsers

- `showDirectoryPicker` is in Chrome, Edge and Opera from 86, and in Chrome on Android from 132.
  Brave has it behind a flag. Firefox and Safari do not have it.
- It needs HTTPS or localhost, and a click of the user. The browser may ask for permission again at
  a later visit; Chrome from 122 offers "Allow on every visit".
- It is blocked in a frame from another origin, so an application [embedded](embedding.md) that way
  cannot offer it. Chromium also refuses some system folders.

Without it, the database stays in memory, as in step 1. The browser's own storage (OPFS, or IDBFS as
for the settings) could keep it between visits instead. To decide: whether that is part of this step.

## Step 3: volumes over time in one series

Two time points in one series are loaded as one volume with interleaved slices, and a warning.
`MultiVolumeImporterPlugin` is meant for such series, but needs `vtkMRMLMultiVolumeNode`, so it is
left out of the core wheel.

- [ ] Build `MultiVolumeExplorer`, which has that node class.
- [ ] Package the plugin, and see which of these series it then tells apart.

## Step 4: segmentations, parametric maps, structured reports

The plugins for SEG, parametric maps and TID 1500 are in Slicer's core. They run the programs of
dcmqi with `subprocess`, and a page cannot start programs. They recognize the objects, but cannot
load them.

- [ ] Upstream, in Slicer: put the calls of dcmqi in one method of `DICOMPlugin` that can be
  overridden.
- [ ] Here: override it with dcmqi built for WebAssembly. There are two ways to have that:
  - **Build DCMTK and dcmqi with the application**, DCMTK in `40-deps.sh`: one ITK and one DCMTK in
    the page, at revisions pinned here. DCMTK is also one of the two libraries that SlicerRT's DICOM
    modules wait for. Whether it builds as a shared side module has to be tried first.
  - **Use `itkwasm-dicom`**, which has both compiled already: quicker, but it brings a second ITK
    into the page, and the version of dcmqi that ITK-Wasm chose.
- [ ] TID 1500 also needs highdicom, which needs `pyjpegls`, which is not available for Pyodide.

## Step 5: DICOMweb

A page cannot open the network connections of DIMSE (`storescu`, `getscu`), so DICOMweb takes its
place: QIDO-RS to search, WADO-RS to retrieve. CTK's schema is ready for it: `Images` has a `URL`
beside `Filename`, so an instance on a server is a row like any other, in the same list as local
ones.

The server has to allow requests from the page (CORS). The panel should say so when one does not.

## Not planned

- **Export to DICOM**, including STOW-RS.
- **RT structures and doses**: SlicerRT's DICOM modules need DCMTK and Plastimatch, and neither is
  built for WebAssembly.
- **"Advanced"**, the desktop's choice among the ways to load a series. It could be added to the list
  of step 2.
