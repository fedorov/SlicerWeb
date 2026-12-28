"""ctkDICOMDatabase and ctkDICOMIndexer without CTK: the DICOM database the DICOM plugins read.

Slicer's DICOM plugins (Modules/Scripted/DICOMPlugins) and DICOMLib know the files they examine by
``slicer.dicomDatabase``: which files a series has, and the value of a tag in a file. On the desktop
that is CTK's ctkDICOMDatabase, a Qt class that keeps an SQLite database and reads files with DCMTK.
Here the same interface is kept over the same database - the tables of CTK's schema - with Python's
sqlite3, and files are read with pydicom.

Where the database is, is openDatabase()'s to say: a file of the virtual file system, which is in
memory (see slicerweb.dicom, which opens one there), or one of a folder of the computer.
"""

import collections
import contextlib
import datetime
import logging
import os
import shutil
import sqlite3

from .qtcompat.core import QObject, Signal

logger = logging.getLogger("slicerweb.dicom")

SCHEMA_VERSION = "0.8.1"

# The tables of CTK's dicom-schema.sql that hold what is in the files. The columns are CTK's, by
# name and order; what the desktop's browser shows (Displayed...) stays empty, as it does in CTK
# until the browser asks for it.
_SCHEMA = """
CREATE TABLE 'SchemaInfo' ( 'Version' VARCHAR(1024) NOT NULL );
CREATE TABLE 'Images' (
  'SOPInstanceUID' VARCHAR(64) NOT NULL, 'Filename' VARCHAR(1024) NULL, 'URL' VARCHAR(2048) NULL,
  'SeriesInstanceUID' VARCHAR(64) NOT NULL, 'InsertTimestamp' VARCHAR(20) NOT NULL,
  'DisplayedFieldsUpdatedTimestamp' DATETIME NULL, PRIMARY KEY ('SOPInstanceUID') );
CREATE TABLE 'Patients' (
  'UID' INTEGER PRIMARY KEY AUTOINCREMENT, 'PatientsName' VARCHAR(255) NULL, 'PatientID' VARCHAR(255) NULL,
  'PatientsBirthDate' DATE NULL, 'PatientsBirthTime' TIME NULL, 'PatientsSex' VARCHAR(1) NULL,
  'PatientsAge' VARCHAR(10) NULL, 'PatientsComments' VARCHAR(255) NULL, 'InsertTimestamp' VARCHAR(20) NOT NULL,
  'DisplayedPatientsName' VARCHAR(255) NULL, 'DisplayedNumberOfStudies' INT NULL,
  'DisplayedLastStudyDate' DATE NULL, 'DisplayedFieldsUpdatedTimestamp' DATETIME NULL,
  'Connections' VARCHAR(2048) NULL );
CREATE TABLE 'Studies' (
  'StudyInstanceUID' VARCHAR(64) NOT NULL, 'PatientsUID' INT NOT NULL, 'StudyID' VARCHAR(255) NULL,
  'StudyDate' DATE NULL, 'StudyTime' VARCHAR(20) NULL, 'StudyDescription' VARCHAR(255) NULL,
  'AccessionNumber' VARCHAR(255) NULL, 'ModalitiesInStudy' VARCHAR(255) NULL,
  'InstitutionName' VARCHAR(255) NULL, 'ReferringPhysician' VARCHAR(255) NULL,
  'PerformingPhysiciansName' VARCHAR(255) NULL, 'InsertTimestamp' VARCHAR(20) NOT NULL,
  'DisplayedNumberOfSeries' INT NULL, 'DisplayedFieldsUpdatedTimestamp' DATETIME NULL,
  PRIMARY KEY ('StudyInstanceUID') );
CREATE TABLE 'Series' (
  'SeriesInstanceUID' VARCHAR(64) NOT NULL, 'StudyInstanceUID' VARCHAR(64) NOT NULL, 'SeriesNumber' INT NULL,
  'SeriesDate' DATE NULL, 'SeriesTime' VARCHAR(20) NULL, 'SeriesDescription' VARCHAR(255) NULL,
  'Modality' VARCHAR(20) NULL, 'BodyPartExamined' VARCHAR(255) NULL, 'FrameOfReferenceUID' VARCHAR(64) NULL,
  'AcquisitionNumber' INT NULL, 'ContrastAgent' VARCHAR(255) NULL, 'ScanningSequence' VARCHAR(45) NULL,
  'EchoNumber' INT NULL, 'TemporalPosition' INT NULL, 'InsertTimestamp' VARCHAR(20) NOT NULL,
  'DisplayedCount' INT NULL, 'DisplayedSize' VARCHAR(20) NULL, 'DisplayedNumberOfFrames' INT NULL,
  'DisplayedFieldsUpdatedTimestamp' DATETIME NULL, PRIMARY KEY ('SeriesInstanceUID') );
CREATE TABLE 'Directories' ( 'Dirname' VARCHAR(1024), PRIMARY KEY ('Dirname') );
CREATE INDEX 'ImagesFilenameIndex' ON 'Images' ('Filename');
CREATE INDEX 'ImagesSeriesIndex' ON 'Images' ('SeriesInstanceUID');
CREATE INDEX 'SeriesStudyIndex' ON 'Series' ('StudyInstanceUID');
CREATE INDEX 'StudiesPatientIndex' ON 'Studies' ('PatientsUID');
"""
_TABLES = ("SchemaInfo", "Images", "Patients", "Studies", "Series", "Directories")

# What a column of a table is read from: (column, tag, kind)
_STUDY_COLUMNS = (
    ("StudyID", "0020,0010", "text"), ("StudyDate", "0008,0020", "date"), ("StudyTime", "0008,0030", "text"),
    ("StudyDescription", "0008,1030", "text"), ("AccessionNumber", "0008,0050", "text"),
    ("ModalitiesInStudy", "0008,0061", "text"), ("InstitutionName", "0008,0080", "text"),
    ("ReferringPhysician", "0008,0090", "text"), ("PerformingPhysiciansName", "0008,1050", "text"))
_SERIES_COLUMNS = (
    ("SeriesNumber", "0020,0011", "integer"), ("SeriesDate", "0008,0021", "date"), ("SeriesTime", "0008,0031", "text"),
    ("SeriesDescription", "0008,103E", "text"), ("Modality", "0008,0060", "text"),
    ("BodyPartExamined", "0018,0015", "text"), ("FrameOfReferenceUID", "0020,0052", "text"),
    ("AcquisitionNumber", "0020,0012", "integer"), ("ContrastAgent", "0018,0010", "text"),
    ("ScanningSequence", "0018,0020", "text"), ("EchoNumber", "0018,0086", "integer"),
    ("TemporalPosition", "0020,0100", "integer"))
_PATIENT_COLUMNS = (
    ("PatientsBirthDate", "0010,0030", "date"), ("PatientsBirthTime", "0010,0032", "text"),
    ("PatientsSex", "0010,0040", "text"), ("PatientsComments", "0010,4000", "text"))

_SOP_INSTANCE_UID, _STUDY_UID, _SERIES_UID = "0008,0018", "0020,000D", "0020,000E"
_PATIENT_ID, _PATIENT_NAME = "0010,0020", "0010,0010"

# Pixel data (integer, float, double): a header ends where they begin
_PIXEL_DATA_TAGS = (0x7FE00008, 0x7FE00009, 0x7FE00010)
_PIXEL_DATA = "7FE0,0010"

#: A value that is in the file but is not kept, as CTK has it: it exists, and reads as empty
_NOT_STORED = object()

MEDIA_STORAGE_DIRECTORY = "1.2.840.10008.1.3.10"


def isDicomFile(path):
    """Whether the file says it is a DICOM file ("DICM" after the 128 bytes of its preamble)."""
    try:
        with open(path, "rb") as f:
            f.seek(128)
            return f.read(4) == b"DICM"
    except OSError:
        return False


def _tag(tag, element=None):
    """'GGGG,EEEE' in upper case, from that in any case or from a group and an element."""
    return f"{int(tag):04X},{int(element):04X}" if element is not None else str(tag).upper()


def _value_text(element):
    """The value of a data element as DCMTK gives it: values are separated by backslashes."""
    value = element.value
    if value is None or element.VR == "SQ":
        return ""
    if isinstance(value, (bytes, bytearray)):
        return "\\".join(f"{b:02x}" for b in value)
    if element.VR == "AT":
        values = [value] if isinstance(value, int) else value
        return "\\".join(f"({int(v) >> 16:04x},{int(v) & 0xFFFF:04x})" for v in values)
    if isinstance(value, str) or not hasattr(value, "__iter__"):
        return str(value)
    if element.VR == "PN" and type(value).__name__ == "PersonName":
        return str(value)
    return "\\".join("" if v is None else str(v) for v in value)


class Header:
    """The data elements of a file up to its pixel data, which is not read."""

    def __init__(self, path):
        from pydicom.filereader import read_partial

        self.pixelDataTag = None

        def reachedPixelData(tag, VR, length):
            if tag in _PIXEL_DATA_TAGS:
                self.pixelDataTag = _tag(int(tag) >> 16, int(tag) & 0xFFFF)
            return self.pixelDataTag is not None

        # (force: files of older systems have no preamble. Such a file, and any file that is not
        # DICOM at all, is told from the UIDs it has.)
        with open(path, "rb") as f:
            self.dataset = read_partial(f, stop_when=reachedPixelData, force=True)

    def value(self, tag):
        """Text of a tag, None where the file does not have it, or _NOT_STORED for pixel data."""
        if tag == self.pixelDataTag:
            return _NOT_STORED if tag == _PIXEL_DATA else ""
        group, element = tag.split(",")
        key = (int(group, 16) << 16) | int(element, 16)
        if key not in self.dataset:
            return None
        try:
            return _value_text(self.dataset[key])
        except Exception:
            # a value that is not what its type says: DCMTK reads such ones too, or leaves them empty
            logger.debug("Tag %s could not be read", tag, exc_info=True)
            return ""

    def isDirectory(self):
        """A DICOMDIR, which lists the files of a disc and holds no image itself."""
        meta = getattr(self.dataset, "file_meta", None)
        return str(getattr(meta, "MediaStorageSOPClassUID", "")) == MEDIA_STORAGE_DIRECTORY


def readHeader(path):
    """The header of a DICOM file (Header), or None where it is not one.

    Raises ModuleNotFoundError where pydicom is not installed yet: the page installs it and runs
    the call again (see slicerweb.packages).
    """
    import pydicom  # noqa: F401

    try:
        header = Header(path)
        if header.isDirectory() or (header.value(_SOP_INSTANCE_UID) and header.value(_STUDY_UID)):
            return header
    except Exception:
        logger.debug("%s could not be read as DICOM", path, exc_info=True)
    return None


def _now():
    return datetime.datetime.now().isoformat(timespec="milliseconds")


def _column_value(text, kind):
    text = (text or "") if text is not _NOT_STORED else ""
    if kind == "date":
        digits = text.strip()
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}" if len(digits) == 8 and digits.isdigit() else None
    if kind == "integer":
        try:
            return int(text.split("\\")[0])
        except ValueError:
            return 0
    return text


class ctkDICOMDatabase(QObject):
    """The interface of CTK's class of this name, as far as Slicer's Python code uses it."""

    opened = Signal("opened()")
    closed = Signal("closed()")
    databaseChanged = Signal("databaseChanged()")
    patientAdded = Signal("patientAdded(int,QString,QString,QString)")
    studyAdded = Signal("studyAdded(QString)")
    seriesAdded = Signal("seriesAdded(QString)")
    instanceAdded = Signal("instanceAdded(QString)")

    def __init__(self, databaseFile=None):
        super().__init__(None)
        self._db = None
        self._filename = ""
        self._batchDepth = 0
        #: Tags whose values are kept when a file is inserted, so that the file is not read again
        self.tagsToPrecache = []
        self.indexingThreadCount = 0
        self._headerOfFile = {}
        self._forget()
        if databaseFile:
            self.openDatabase(databaseFile)

    def _forget(self):
        self._values = {}     # SOP instance UID -> {tag: text, None or _NOT_STORED}
        self._instances = {}  # file name -> SOP instance UID, as looked up in the database
        self._headers = collections.OrderedDict()  # the headers read last, by file name

    # ------------------------------------------------------------------ the database itself
    @property
    def isOpen(self):
        return self._db is not None

    @property
    def databaseFilename(self):
        return self._filename

    @property
    def databaseDirectory(self):
        """The folder of the database file, which files are copied into (dicom/)."""
        return os.path.dirname(self._filename) if self._filename and not self.isInMemory() else ""

    def isInMemory(self):
        return self._filename == ":memory:"

    def openDatabase(self, databaseFile, connectionName=""):
        """Open the database file, and make the tables of the database if it is a new one."""
        self.closeDatabase()
        databaseFile = str(databaseFile)
        if databaseFile != ":memory:":
            databaseFile = os.path.abspath(databaseFile)
            os.makedirs(os.path.dirname(databaseFile), exist_ok=True)
        # (autocommit: _batch() begins and ends transactions)
        self._db = sqlite3.connect(databaseFile, isolation_level=None)
        self._filename = databaseFile
        try:
            if not self._rows("SELECT name FROM sqlite_master WHERE type='table' AND name='SchemaInfo'"):
                self._createTables()
        except sqlite3.DatabaseError:
            logger.error("%s is not a DICOM database", databaseFile)
            self.closeDatabase()
            return False
        self.opened.emit()
        return True

    def closeDatabase(self):
        if self._db is None:
            return
        self._db.close()
        self._db = None
        self._filename = ""
        self._forget()
        self.closed.emit()

    def initializeDatabase(self, schemaFile=""):
        """Empty the database."""
        if self._db is None:
            return False
        with self._batch():
            for table in _TABLES:
                self._db.execute(f"DROP TABLE IF EXISTS '{table}'")
            self._createTables()
        self._forget()
        self.databaseChanged.emit()
        return True

    def _createTables(self):
        with self._batch():
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    self._db.execute(statement)
            self._db.execute("INSERT INTO SchemaInfo VALUES (?)", (SCHEMA_VERSION,))

    def schemaVersion(self):
        """The version of the schema this class makes."""
        return SCHEMA_VERSION

    def schemaVersionLoaded(self):
        """The version of the schema of the open database."""
        return self._first("SELECT Version FROM SchemaInfo") if self.isOpen else ""

    @contextlib.contextmanager
    def _batch(self):
        """Write what is written in this context at once (and not at all if it raises)."""
        self._batchDepth += 1
        try:
            if self._batchDepth == 1:
                self._db.execute("BEGIN")
            yield
        except BaseException:
            if self._batchDepth == 1 and self._db.in_transaction:
                self._db.execute("ROLLBACK")
                self._forget()
            raise
        else:
            if self._batchDepth == 1:
                self._db.execute("COMMIT")
        finally:
            self._batchDepth -= 1

    def _rows(self, query, *parameters):
        return self._db.execute(query, parameters).fetchall() if self._db is not None else []

    def _column(self, query, *parameters):
        return ["" if row[0] is None else str(row[0]) for row in self._rows(query, *parameters)]

    def _first(self, query, *parameters):
        return next(iter(self._column(query, *parameters)), "")

    # ------------------------------------------------------------------ file names
    # A file in the folder of the database is kept by its path in it, so that the folder can be
    # moved, and any other one by its full path (as CTK does)
    def _internalPath(self, path):
        path = os.path.abspath(str(path))
        folder = self.databaseDirectory
        if folder and path.startswith(folder.rstrip("/") + "/"):
            return os.path.relpath(path, folder).replace(os.sep, "/")
        return path

    def _absolutePath(self, path):
        return os.path.join(self.databaseDirectory, path) if path and not os.path.isabs(path) else path

    # ------------------------------------------------------------------ adding files
    def insert(self, filePath, storeFile=False, generateThumbnail=False, *args):
        """Add a file. With storeFile, a copy of it is put in the folder of the database."""
        if self._db is None:
            return
        header = readHeader(str(filePath))
        if header is None or header.isDirectory():
            logger.warning("%s is not a DICOM object, and is not added to the database", filePath)
            return
        self.insertHeader(filePath, header, storeFile)

    def insertHeader(self, filePath, header, storeFile=False):
        """Add a file whose header has been read. Returns its SOP instance UID, or "" if a UID is missing."""
        text = lambda tag: _column_value(header.value(tag), "text")  # noqa: E731
        sopUID, studyUID, seriesUID = text(_SOP_INSTANCE_UID), text(_STUDY_UID), text(_SERIES_UID)
        if not (sopUID and studyUID and seriesUID):
            return ""
        filePath = os.path.abspath(str(filePath))
        with self._batch():
            if storeFile and not self.isInMemory():
                stored = os.path.join(self.databaseDirectory, "dicom", studyUID, seriesUID, sopUID)
                if stored != filePath:
                    os.makedirs(os.path.dirname(stored), exist_ok=True)
                    shutil.copyfile(filePath, stored)
                    filePath = stored
            known = self.fileForInstance(sopUID)
            if known:
                # The same object again, from another file or changed: the last one is what is read
                self._db.execute("DELETE FROM Images WHERE SOPInstanceUID=?", (sopUID,))
                self._instances.pop(known, None)
                self._headers.pop(known, None)
            self._insertHierarchy(header, text, studyUID, seriesUID)
            self._db.execute("INSERT INTO Images (SOPInstanceUID, Filename, URL, SeriesInstanceUID, InsertTimestamp) "
                             "VALUES (?, ?, '', ?, ?)", (sopUID, self._internalPath(filePath), seriesUID, _now()))
        self._instances[filePath] = sopUID
        self._values[sopUID] = {tag: header.value(tag) for tag in {_tag(t) for t in self.tagsToPrecache}}
        self.instanceAdded.emit(sopUID)
        return sopUID

    def _insertHierarchy(self, header, text, studyUID, seriesUID):
        def insert(table, values, columns):
            values = dict(values, InsertTimestamp=_now(),
                          **{column: _column_value(header.value(tag), kind) for column, tag, kind in columns})
            return self._db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                                    tuple(values.values())).lastrowid

        if not self._first("SELECT StudyInstanceUID FROM Studies WHERE StudyInstanceUID=?", studyUID):
            # Files made anonymous may name no patient: the study stands for the patient then (as in CTK)
            patientID = text(_PATIENT_ID) or studyUID
            patientName = text(_PATIENT_NAME) or patientID
            patient = self._first("SELECT UID FROM Patients WHERE PatientID=? AND PatientsName=?", patientID, patientName)
            if not patient:
                patient = insert("Patients", {"PatientsName": patientName, "PatientID": patientID}, _PATIENT_COLUMNS)
                self.patientAdded.emit(int(patient), patientID, patientName, text("0010,0030"))
            insert("Studies", {"StudyInstanceUID": studyUID, "PatientsUID": int(patient)}, _STUDY_COLUMNS)
            self.studyAdded.emit(studyUID)
        if not self._first("SELECT SeriesInstanceUID FROM Series WHERE SeriesInstanceUID=?", seriesUID):
            insert("Series", {"SeriesInstanceUID": seriesUID, "StudyInstanceUID": studyUID}, _SERIES_COLUMNS)
            self.seriesAdded.emit(seriesUID)

    # ------------------------------------------------------------------ patients, studies, series, instances
    def patients(self):
        return self._column("SELECT UID FROM Patients ORDER BY UID")

    def studiesForPatient(self, patientUID):
        return self._column("SELECT StudyInstanceUID FROM Studies WHERE PatientsUID=? ORDER BY rowid", int(patientUID))

    def seriesForStudy(self, studyUID):
        return self._column("SELECT SeriesInstanceUID FROM Series WHERE StudyInstanceUID=? ORDER BY rowid", str(studyUID))

    def instancesForSeries(self, seriesUID, hits=-1):
        return self._column("SELECT SOPInstanceUID FROM Images WHERE SeriesInstanceUID=? ORDER BY rowid LIMIT ?",
                            str(seriesUID), int(hits))

    def filesForSeries(self, seriesUID, hits=-1):
        """The files of a series, in the order they were added (at most *hits*, if not negative)."""
        return [self._absolutePath(name) for name in self._column(
            "SELECT Filename FROM Images WHERE SeriesInstanceUID=? ORDER BY rowid LIMIT ?", str(seriesUID), int(hits))]

    def allFiles(self):
        return [self._absolutePath(name) for name in self._column("SELECT Filename FROM Images ORDER BY rowid")]

    def patientForStudy(self, studyUID):
        return self._first("SELECT PatientsUID FROM Studies WHERE StudyInstanceUID=?", str(studyUID))

    def studyForSeries(self, seriesUID):
        return self._first("SELECT StudyInstanceUID FROM Series WHERE SeriesInstanceUID=?", str(seriesUID))

    def seriesForFile(self, fileName):
        return self._first("SELECT SeriesInstanceUID FROM Images WHERE Filename=?", self._internalPath(fileName))

    def instanceForFile(self, fileName):
        path = str(fileName)
        uid = self._instances.get(path)
        if uid is None:
            uid = self._first("SELECT SOPInstanceUID FROM Images WHERE Filename=?", self._internalPath(path))
            if uid:
                self._instances[path] = uid
        return uid

    def fileForInstance(self, sopInstanceUID):
        return self._absolutePath(self._first("SELECT Filename FROM Images WHERE SOPInstanceUID=?", str(sopInstanceUID)))

    def nameForPatient(self, patientUID):
        return self.fieldForPatient("PatientsName", patientUID)

    def descriptionForStudy(self, studyUID):
        return self.fieldForStudy("StudyDescription", studyUID)

    def descriptionForSeries(self, seriesUID):
        return self.fieldForSeries("SeriesDescription", seriesUID)

    def fieldForPatient(self, field, patientUID):
        return self._field("Patients", "UID", field, int(patientUID))

    def fieldForStudy(self, field, studyUID):
        return self._field("Studies", "StudyInstanceUID", field, str(studyUID))

    def fieldForSeries(self, field, seriesUID):
        return self._field("Series", "SeriesInstanceUID", field, str(seriesUID))

    def _field(self, table, key, field, value):
        if field not in [row[1] for row in self._rows(f"PRAGMA table_info('{table}')")]:
            logger.error("The DICOM database has no %s in %s", field, table)
            return ""
        return self._first(f"SELECT {field} FROM {table} WHERE {key}=?", value)

    # ------------------------------------------------------------------ removing
    def removeSeries(self, seriesUID, *args):
        return self._remove([str(seriesUID)])

    def removeStudy(self, studyUID, *args):
        return self._remove(self.seriesForStudy(studyUID))

    def removePatient(self, patientUID, *args):
        return self._remove([series for study in self.studiesForPatient(patientUID) for series in self.seriesForStudy(study)])

    def _remove(self, seriesUIDs):
        """Remove series, and the copies of their files that the database made (never other files)."""
        if self._db is None:
            return False
        copies = [name for uid in seriesUIDs
                  for name in self._column("SELECT Filename FROM Images WHERE SeriesInstanceUID=?", uid)
                  if name.startswith("dicom/")]
        folder = self.databaseDirectory
        with self._batch():
            for uid in seriesUIDs:
                self._db.execute("DELETE FROM Images WHERE SeriesInstanceUID=?", (uid,))
                self._db.execute("DELETE FROM Series WHERE SeriesInstanceUID=?", (uid,))
            self._db.execute("DELETE FROM Studies WHERE StudyInstanceUID NOT IN (SELECT StudyInstanceUID FROM Series)")
            self._db.execute("DELETE FROM Patients WHERE UID NOT IN (SELECT PatientsUID FROM Studies)")
        for name in copies:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(folder, name))
        self._forget()
        self.databaseChanged.emit()
        return True

    # ------------------------------------------------------------------ values
    def _header(self, path):
        header = self._headers.get(path)
        if header is None:
            header = readHeader(path) if os.path.isfile(path) else None
            if header is None:
                return None
            self._headers[path] = header
            while len(self._headers) > 4:   # (a plugin asks for one value after another of a file)
                self._headers.popitem(last=False)
        return header

    def _value(self, fileName, instanceUID, tag):
        """The value of a tag as it is kept: text, None (the file does not have it) or _NOT_STORED."""
        kept = self._values.setdefault(instanceUID, {}) if instanceUID else {}
        if tag not in kept:
            path = str(fileName or self.fileForInstance(instanceUID))
            header = self._header(path) if path else None
            if header is None:
                return None
            kept[tag] = header.value(tag)
        return kept[tag]

    @staticmethod
    def _shown(value):
        return "" if value is None or value is _NOT_STORED else value

    def fileValue(self, fileName, tag, element=None):
        """The value of a tag ("GGGG,EEEE") in a file as text: "" where the file does not have it."""
        return self._shown(self._value(fileName, self.instanceForFile(fileName), _tag(tag, element))) if fileName else ""

    def fileValues(self, fileNames, tag):
        return [self.fileValue(fileName, tag) for fileName in fileNames]

    def fileValueExists(self, fileName, tag, element=None):
        """Whether a file has a value of a tag that is not empty (pixel data included)."""
        return bool(fileName and self._value(fileName, self.instanceForFile(fileName), _tag(tag, element)))

    def instanceValue(self, sopInstanceUID, tag, element=None):
        return self._shown(self._value("", str(sopInstanceUID), _tag(tag, element))) if sopInstanceUID else ""

    def instanceValues(self, sopInstanceUIDs, tag):
        return [self.instanceValue(uid, tag) for uid in sopInstanceUIDs]

    def instanceValueExists(self, sopInstanceUID, tag, element=None):
        return bool(sopInstanceUID and self._value("", str(sopInstanceUID), _tag(tag, element)))

    def groupElementToTag(self, group, element):
        return _tag(group, element)

    def loadFileHeader(self, fileName):
        """Read the header of a file, for headerKeys() and headerValue()."""
        header = self._header(str(fileName))
        self._headerOfFile = {}
        for element in header.dataset if header is not None else ():
            tag = _tag(element.tag.group, element.tag.element)
            self._headerOfFile[tag] = f"({tag.lower()}) {element.VR} [{_value_text(element)}] # {element.VM} {element.keyword}"

    def loadInstanceHeader(self, sopInstanceUID):
        self.loadFileHeader(self.fileForInstance(sopInstanceUID))

    def headerKeys(self):
        return list(self._headerOfFile)

    def headerValue(self, key):
        return self._headerOfFile.get(_tag(key), "")


class ctkDICOMIndexer(QObject):
    """Adds files to a database. It is done when a call returns: there are no threads here."""

    indexingComplete = Signal("indexingComplete(int,int,int,int)")

    def addDirectory(self, database, directoryName, copyFile=False, includeHidden=True):
        """Add the DICOM files of a folder and of the folders in it."""
        self.addListOfFiles(database, [
            os.path.join(folder, name) for folder, _, names in sorted(os.walk(str(directoryName)))
            for name in sorted(names) if includeHidden or not name.startswith(".")], copyFile)

    def addListOfFiles(self, database, fileNames, copyFile=False):
        added = 0
        with database._batch():
            for fileName in fileNames:
                header = readHeader(fileName)
                if header is not None and not header.isDirectory():
                    added += bool(database.insertHeader(fileName, header, copyFile))
        if added:
            database.databaseChanged.emit()
        self.indexingComplete.emit(0, 0, 0, added)

    def addFile(self, database, filePath, copyFile=False):
        self.addListOfFiles(database, [str(filePath)], copyFile)

    def waitForImportFinished(self, msecTimeout=-1):
        return True

    def cancel(self):
        pass
