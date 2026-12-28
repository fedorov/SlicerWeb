"""Loading DICOM files with Slicer's DICOM plugins.

On the desktop the DICOM module imports files into a database, asks each DICOM plugin what it can
load of every series in it (examineForImport), and loads what the surest ones offer. The plugins
(Modules/Scripted/DICOMPlugins, and those of extensions) and DICOMLib are here as they are there.
What this module adds is what they stand on: the database (slicerweb.dicom_database), the
registration of the plugins, and - in place of the DICOM browser, which is Qt - :func:`loadFiles`,
which takes the files the user opened through the same steps.

The database is a file of the virtual file system, which is in memory: it is as short-lived as the
page. It is opened like any other database file, so another one can be opened in its place.

Reading DICOM needs pydicom, which is not installed until a DICOM file is opened. Where it cannot be
had (offline, say), the files are read as one volume by ITK, as they are without the plugins.
"""

import importlib.util
import logging
import os
import re
import sys
import time

import vtk

from . import host, packages, yielding
from .loading_progress import report

logger = logging.getLogger("slicerweb.dicom")

#: The key of the settings where the folder of the database is (slicer.dicomDatabaseDirectorySettingsKey)
DATABASE_DIRECTORY_KEY = "DatabaseDirectory_0.8.1"
DATABASE_FILE = "ctkDICOM.sql"

_PLUGIN_CLASS = re.compile(r"^class (\w+)\b(.*)$", re.MULTILINE)

#: Files looked at for plugins: a module that registers one is loaded once
_examinedFiles = set()


def install():
    """slicer.dicomDatabase, ctk.ctkDICOMDatabase... for the plugins and for modules that use DICOM."""
    import ctk
    import slicer

    from .dicom_database import ctkDICOMDatabase, ctkDICOMIndexer

    ctk.ctkDICOMDatabase = ctkDICOMDatabase
    ctk.ctkDICOMIndexer = ctkDICOMIndexer
    # The DICOM module of the desktop is its DICOM browser. Modules only ask whether it is there.
    if not hasattr(slicer.modules, "DICOMInstance"):
        slicer.modules.DICOMInstance = type("DICOMInstance", (), {"browserWidget": None})()
    if not hasattr(slicer.modules, "dicomPlugins"):
        slicer.modules.dicomPlugins = {}

    directory = os.path.join(slicer.app.temporaryPath, "DICOMDatabase")
    slicer.dicomDatabaseDirectorySettingsKey = DATABASE_DIRECTORY_KEY
    settings = slicer.app.userSettings()
    if settings.value(DATABASE_DIRECTORY_KEY) != directory:
        settings.update({DATABASE_DIRECTORY_KEY: directory})
    slicer.dicomDatabase = ctkDICOMDatabase()
    slicer.dicomDatabase.openDatabase(os.path.join(directory, DATABASE_FILE))


# ---------------------------------------------------------------------------- plugins
def loadPlugins():
    """Register the DICOM plugins of the application and of the extensions; returns whether there are any.

    A plugin is a Python file beside the scripted modules, whose class of the same name is not a
    module but puts a class in slicer.modules.dicomPlugins. They are looked for when DICOM files
    are opened, so an extension installed meanwhile brings its own, and opening the page is not
    made longer by them.
    """
    import slicer

    for directory in slicer.app.moduleManager().modulePaths():
        if not os.path.isdir(directory):
            continue
        for fileName in sorted(os.listdir(directory)):
            path = os.path.join(directory, fileName)
            if fileName.endswith(".py") and path not in _examinedFiles:
                _registerPlugin(path)
                _examinedFiles.add(path)
    return bool(slicer.modules.dicomPlugins)


def _registerPlugin(path):
    from .modules import _ModuleParent

    name = os.path.splitext(os.path.basename(path))[0]
    try:
        with open(path, encoding="utf8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return
    if "dicomPlugins" not in text:
        return
    bases = dict(_PLUGIN_CLASS.findall(text)).get(name)
    if bases is None or "ScriptedLoadableModule" in bases:
        return   # (a module registers its plugin when the module manager loads it)
    if os.path.dirname(path) not in sys.path:
        sys.path.append(os.path.dirname(path))
    try:
        getattr(importlib.import_module(name), name)(_ModuleParent(name, path))
    except ModuleNotFoundError as error:
        # a package the plugin needs: the page is asked for it, and this is run again
        if not error.name or packages.require_optional(error.name):
            logger.exception("The DICOM plugin %s could not be loaded", name)
        else:
            logger.warning("The DICOM plugin %s is not used: it needs %s, which is not available", name, error.name)
    except Exception:
        logger.exception("The DICOM plugin %s could not be loaded", name)


# ---------------------------------------------------------------------------- files
def _mayBeDicom(path):
    from .dicom_database import isDicomFile

    name = os.path.basename(path)
    extension = os.path.splitext(name)[1].lower()
    # (files without the DICOM preamble are told by their names: 1.2.840.113619.2.55 is a UID)
    return extension in (".dcm", ".ima", "") or re.fullmatch(r"[\d.]+", name) is not None or isDicomFile(path)


class _Progress:
    """Tells the page how far along the loading is, and lets it draw."""

    def __init__(self):
        self.last = 0.0

    def __call__(self, message, fraction=None, detail="", force=False):
        now = time.monotonic()
        if force or now - self.last >= 0.1:
            report(message, fraction, detail)
            yielding.yield_to_browser(force=True)
            self.last = time.monotonic()


def loadFiles(fileNames, properties=None, addMessage=None):
    """Load the DICOM files among *fileNames* with the DICOM plugins.

    Returns the IDs of the loaded nodes, and the files that are left for the other readers: all of
    them where there is no DICOM object, or nothing to read one with.
    addMessage(text, error) is given what the user should know.
    """
    fileNames = list(dict.fromkeys(str(f) for f in fileNames))
    candidates = [f for f in fileNames if os.path.isfile(f) and _mayBeDicom(f)]
    addMessage = addMessage or (lambda text, error=True: logger.log(logging.ERROR if error else logging.WARNING, text))
    if not candidates or importlib.util.find_spec("DICOMLib") is None:
        return [], fileNames
    if not packages.require_optional("pydicom"):
        from .dicom_database import isDicomFile

        if any(isDicomFile(f) for f in candidates):
            addMessage("The DICOM files were read as a single volume, without telling series or time points apart: "
                       "the Python package pydicom, which this needs, could not be installed. "
                       "Check the network connection, and open the page again.", False)
        return [], fileNames
    if not loadPlugins():
        return [], fileNames

    progress = _Progress()
    headers, directories = _readHeaders(candidates, progress)
    if not headers:
        if not directories:
            return [], fileNames
        addMessage("A DICOMDIR only lists the files of a disc. Open the folder it is in, with the files.", True)
        return [], [f for f in fileNames if f not in directories]
    left = []
    for fileName in fileNames:
        if fileName in headers or fileName in directories:
            continue
        if fileName in candidates:
            # README, LICENSE, VERSION... of a folder of DICOM files
            logger.info("%s is not DICOM, and is not loaded", fileName)
        else:
            left.append(fileName)
    return _loadSeries(_addToDatabase(headers), properties or {}, addMessage, progress), left


def _readHeaders(paths, progress):
    """{path: header} of the DICOM objects, and the DICOMDIR files."""
    from .dicom_database import readHeader

    headers, directories = {}, set()
    for index, path in enumerate(paths):
        progress("Reading DICOM files", index / len(paths), f"{index} of {len(paths)} files", force=index == 0)
        header = readHeader(path)
        if header is None:
            continue
        if header.isDirectory():
            directories.add(path)
        else:
            headers[path] = header
    return headers, directories


def _addToDatabase(headers):
    """Add files to the database. Returns the files of each series, {series UID: [path]}.

    Only what is opened now is loaded, and not what the database had of the same series before.
    """
    import slicer

    database = slicer.dicomDatabase
    tags = {tag for plugin in _pluginInstances().values() for tag in getattr(plugin, "tags", {}).values()}
    database.tagsToPrecache = sorted(tags | set(database.tagsToPrecache))
    files = {}
    with database._batch():
        for path, header in headers.items():
            uid = database.insertHeader(path, header)
            if uid:
                files[uid] = path   # (of two files of the same object, one is loaded)
    database.databaseChanged.emit()
    series = {}
    for path in files.values():
        series.setdefault(database.seriesForFile(path), []).append(path)
    return series


def _pluginInstances():
    import slicer
    from DICOMLib import DICOMUtils

    instances = {}
    for name in DICOMUtils.getDefaultPluginClassNames():
        try:
            instances[name] = slicer.modules.dicomPlugins[name]()
        except Exception:
            logger.exception("The DICOM plugin %s could not be created", name)
    return instances


# ---------------------------------------------------------------------------- loading
def _keepErrors(plugin, errors):
    """Keep what a plugin raises: DICOMUtils logs it, and says only that the plugin failed."""

    def keeping(method, key):
        def call(argument):
            try:
                return method(argument)
            except Exception as error:
                errors[key(argument)] = error
                raise

        return call

    plugin.examineForImport = keeping(plugin.examineForImport, lambda fileLists: type(plugin).__name__)
    plugin.load = keeping(plugin.load, id)


def _reason(error):
    text = str(error).strip()
    if "dcmqi" in text:
        return "it is read by a native program, dcmqi, which does not run in the browser yet"
    return text or type(error).__name__


def _loadSeries(series, properties, addMessage, progress):
    import slicer
    from DICOMLib import DICOMUtils

    if not series:
        return []
    database = slicer.dicomDatabase
    instances, errors = _pluginInstances(), {}
    for plugin in instances.values():
        _keepErrors(plugin, errors)
    loadablesByPlugin, _ = DICOMUtils.getLoadablesFromFileLists(
        list(series.values()), list(instances), pluginInstances=instances,
        progressCallback=lambda name, percent: progress("Examining DICOM files", percent / 100))
    DICOMUtils.selectHighestConfidenceLoadables(loadablesByPlugin)
    selected = [(plugin, loadable) for plugin, loadables in loadablesByPlugin.items()
                for loadable in loadables if loadable.selected]
    if len(selected) == 1 and properties.get("name"):
        selected[0][1].name = properties["name"]

    count = len(selected)
    # (the callback is called before each loadable, with the share there will be after it)
    loadedIDs = DICOMUtils.loadLoadables(loadablesByPlugin, progressCallback=lambda name, percent: progress(
        f"Loading {name}", max(0.0, percent / 100 - 1 / count) if count > 1 else None, force=True)) if selected else []
    loadedIDs = [i for i in loadedIDs if slicer.mrmlScene.GetNodeByID(i) is not None]

    if not loadedIDs:
        # A package a plugin needs is installed by the page, which then runs this again. (Not where
        # something was loaded: it would be there twice.)
        for error in errors.values():
            if isinstance(error, ModuleNotFoundError) and error.name:
                packages.require_optional(error.name)

    for plugin, loadable in selected:
        if not getattr(loadable, "loadSuccess", False):
            error = errors.get(id(loadable))
            addMessage(f"Could not load {loadable.name} as {plugin.loadType}"
                       + (f": {_reason(error)}." if error is not None else "."), True)
        elif loadable.warning:
            addMessage(f"{loadable.name}: {loadable.warning.strip()}", False)
    examined = {database.seriesForFile(f) for _, loadable in selected for f in loadable.files}
    for uid in series:
        if uid not in examined:
            addMessage(_notSupported(uid), not loadedIDs)
    if loadedIDs:
        host.emit("nodes-loaded", {"fileName": next(iter(series.values()))[0], "nodeIDs": loadedIDs})
    return loadedIDs


def _notSupported(seriesUID):
    """What to say of a series that no plugin can load."""
    import slicer

    database = slicer.dicomDatabase
    modality = database.fieldForSeries("Modality", seriesUID)
    name = database.descriptionForSeries(seriesUID) or f"series {database.fieldForSeries('SeriesNumber', seriesUID)}"
    if modality.startswith("RT"):
        return f"{name} ({modality}) was not loaded: radiation therapy objects are read by SlicerRT, which has no DICOM support in the browser yet."
    return f"{name} was not loaded: no DICOM plugin reads this kind of data ({modality or 'no modality'})."
