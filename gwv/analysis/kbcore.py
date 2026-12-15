# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
analysis/kbcore.py — CSS 3.0 table definitions as standalone SQLAlchemy ORM models.

Replaces pisces.tables.kbcore.  All 21 CSS 3.0 tables are defined here (and
created in every project database) so GWV has zero external dependency on
Pisces.  Column names, types, primary keys, and unique constraints match the
NNSA KB Core schema exactly.

Tables actively used by GWV:
  Site, Sitechan, Sensor, Instrument, Wfdisc, Arrival, Detection, Origin,
  Event, Assoc, Origerr, Netmag, Stamag, Amplitude, Lastid

Stub tables included for future use:
  Affiliation, Gregion, Network, Remark, Sregion, Wftag
"""

from datetime import datetime
from sqlalchemy import (
    Column, Integer, Float, String, DateTime,
    PrimaryKeyConstraint,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()


# ── Affiliation ──────────────────────────────────────────────────────────────

class Affiliation(Base):
    __tablename__ = 'affiliation'
    __table_args__ = (
        PrimaryKeyConstraint('net', 'sta', 'time'),
    )
    net     = Column(String(8),  nullable=False)
    sta     = Column(String(6),  nullable=False)
    time    = Column(Float,      nullable=False)
    endtime = Column(Float)
    lddate  = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Amplitude ────────────────────────────────────────────────────────────────

class Amplitude(Base):
    __tablename__ = 'amplitude'
    __table_args__ = (
        PrimaryKeyConstraint('ampid'),
    )
    ampid    = Column(Integer,    nullable=False)
    arid     = Column(Integer)
    parid    = Column(Integer)
    chan     = Column(String(8))
    amp      = Column(Float)
    per      = Column(Float)
    snr      = Column(Float)
    amptime  = Column(Float)
    time     = Column(Float)
    duration = Column(Float)
    deltaf   = Column(Float)
    amptype  = Column(String(8))
    units    = Column(String(15))
    clip     = Column(String(1))
    inarrival = Column(String(1))
    auth     = Column(String(20))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Arrival ──────────────────────────────────────────────────────────────────

class Arrival(Base):
    __tablename__ = 'arrival'
    __table_args__ = (
        PrimaryKeyConstraint('arid'),
    )
    sta      = Column(String(6))
    time     = Column(Float)
    arid     = Column(Integer,    nullable=False)
    jdate    = Column(Integer)
    stassid  = Column(Integer)
    chanid   = Column(Integer)
    chan     = Column(String(8))
    iphase   = Column(String(8))
    stype    = Column(String(1))
    deltim   = Column(Float)
    azimuth  = Column(Float)
    delaz    = Column(Float)
    slow     = Column(Float)
    delslo   = Column(Float)
    ema      = Column(Float)
    rect     = Column(Float)
    amp      = Column(Float)
    per      = Column(Float)
    logat    = Column(Float)
    clip     = Column(String(1))
    fm       = Column(String(2))
    snr      = Column(Float)
    qual     = Column(String(1))
    auth     = Column(String(20))
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Assoc ────────────────────────────────────────────────────────────────────
# NOTE: Pisces incorrectly adds UniqueConstraint('arid') here.  The correct
# CSS 3.0 primary key is (arid, orid) — the same arrival may be associated
# to multiple origins.  This definition is correct from the start, so the
# runtime _fix_assoc_schema() workaround is no longer needed.

class Assoc(Base):
    __tablename__ = 'assoc'
    __table_args__ = (
        PrimaryKeyConstraint('arid', 'orid'),
    )
    arid     = Column(Integer,    nullable=False)
    orid     = Column(Integer,    nullable=False)
    sta      = Column(String(6))
    phase    = Column(String(8))
    belief   = Column(Float)
    delta    = Column(Float)
    seaz     = Column(Float)
    esaz     = Column(Float)
    timeres  = Column(Float)
    timedef  = Column(String(1))
    azres    = Column(Float)
    azdef    = Column(String(1))
    slores   = Column(Float)
    slodef   = Column(String(1))
    emares   = Column(Float)
    wgt      = Column(Float)
    vmodel   = Column(String(15))
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Detection ────────────────────────────────────────────────────────────────
# NNSA KB extension table: one row per detection/pick recording the detector
# (or analyst-viewer) processing state.  GWV uses it for filter provenance:
# tagname='arid', srcid=auth, state = detector state, filter = filter string.

class Detection(Base):
    __tablename__ = 'detection'
    __table_args__ = (
        PrimaryKeyConstraint('sta', 'chan', 'time', 'arid'),
    )
    srcid    = Column(String(64))
    tagname  = Column(String(8))
    sta      = Column(String(6),  nullable=False)
    chan     = Column(String(8),  nullable=False)
    time     = Column(Float,      nullable=False)
    arid     = Column(Integer,    nullable=False)
    state    = Column(String(3))
    filter   = Column(String(30))
    snr      = Column(Float)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Event ────────────────────────────────────────────────────────────────────

class Event(Base):
    __tablename__ = 'event'
    __table_args__ = (
        PrimaryKeyConstraint('evid'),
    )
    evid     = Column(Integer,    nullable=False)
    evname   = Column(String(32))
    prefor   = Column(Integer)
    auth     = Column(String(20))
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Gregion ──────────────────────────────────────────────────────────────────

class Gregion(Base):
    __tablename__ = 'gregion'
    __table_args__ = (
        PrimaryKeyConstraint('grn'),
    )
    grn      = Column(Integer,    nullable=False)
    grname   = Column(String(40))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Instrument ───────────────────────────────────────────────────────────────

class Instrument(Base):
    __tablename__ = 'instrument'
    __table_args__ = (
        PrimaryKeyConstraint('inid'),
    )
    inid     = Column(Integer,    nullable=False)
    insname  = Column(String(50))
    instype  = Column(String(6))
    band     = Column(String(1))
    digital  = Column(String(1))
    samprate = Column(Float)
    ncalib   = Column(Float)
    ncalper  = Column(Float)
    dir      = Column(String(64))
    dfile    = Column(String(32))
    rsptype  = Column(String(6))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Lastid ───────────────────────────────────────────────────────────────────

class Lastid(Base):
    __tablename__ = 'lastid'
    __table_args__ = (
        PrimaryKeyConstraint('keyname'),
    )
    keyname  = Column(String(15), nullable=False)
    keyvalue = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Netmag ───────────────────────────────────────────────────────────────────

class Netmag(Base):
    __tablename__ = 'netmag'
    __table_args__ = (
        PrimaryKeyConstraint('magid'),
    )
    magid       = Column(Integer,    nullable=False)
    net         = Column(String(8))
    orid        = Column(Integer)
    evid        = Column(Integer)
    magtype     = Column(String(6))
    nsta        = Column(Integer)
    magnitude   = Column(Float)
    uncertainty = Column(Float)
    auth        = Column(String(20))
    commid      = Column(Integer)
    lddate      = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Network ──────────────────────────────────────────────────────────────────

class Network(Base):
    __tablename__ = 'network'
    __table_args__ = (
        PrimaryKeyConstraint('net'),
    )
    net      = Column(String(8),  nullable=False)
    netname  = Column(String(80))
    nettype  = Column(String(4))
    auth     = Column(String(20))
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Origerr ──────────────────────────────────────────────────────────────────

class Origerr(Base):
    __tablename__ = 'origerr'
    __table_args__ = (
        PrimaryKeyConstraint('orid'),
    )
    orid     = Column(Integer,    nullable=False)
    sxx      = Column(Float)
    syy      = Column(Float)
    szz      = Column(Float)
    stt      = Column(Float)
    sxy      = Column(Float)
    sxz      = Column(Float)
    syz      = Column(Float)
    stx      = Column(Float)
    sty      = Column(Float)
    stz      = Column(Float)
    sdobs    = Column(Float)
    smajax   = Column(Float)
    sminax   = Column(Float)
    strike   = Column(Float)
    sdepth   = Column(Float)
    stime    = Column(Float)
    conf     = Column(Float)
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Origin ───────────────────────────────────────────────────────────────────

class Origin(Base):
    __tablename__ = 'origin'
    __table_args__ = (
        PrimaryKeyConstraint('orid'),
    )
    lat       = Column(Float)
    lon       = Column(Float)
    depth     = Column(Float)
    time      = Column(Float)
    orid      = Column(Integer,    nullable=False)
    evid      = Column(Integer)
    jdate     = Column(Integer)
    nass      = Column(Integer)
    ndef      = Column(Integer)
    ndp       = Column(Integer)
    grn       = Column(Integer)
    srn       = Column(Integer)
    etype     = Column(String(7))
    depdp     = Column(Float)
    dtype     = Column(String(1))
    mb        = Column(Float)
    mbid      = Column(Integer)
    ms        = Column(Float)
    msid      = Column(Integer)
    ml        = Column(Float)
    mlid      = Column(Integer)
    algorithm = Column(String(15))
    auth      = Column(String(20))
    commid    = Column(Integer)
    lddate    = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Remark ───────────────────────────────────────────────────────────────────

class Remark(Base):
    __tablename__ = 'remark'
    __table_args__ = (
        PrimaryKeyConstraint('commid', 'lineno'),
    )
    commid   = Column(Integer,    nullable=False)
    lineno   = Column(Integer,    nullable=False)
    remark   = Column(String(80))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Sensor ───────────────────────────────────────────────────────────────────

class Sensor(Base):
    __tablename__ = 'sensor'
    __table_args__ = (
        PrimaryKeyConstraint('sta', 'chan', 'time', 'endtime'),
    )
    sta      = Column(String(6),  nullable=False)
    chan     = Column(String(8),  nullable=False)
    time     = Column(Float,      nullable=False)
    endtime  = Column(Float,      nullable=False)
    inid     = Column(Integer)
    chanid   = Column(Integer)
    jdate    = Column(Integer)
    calratio = Column(Float)
    calper   = Column(Float)
    tshift   = Column(Float)
    instant  = Column(String(1))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Site ─────────────────────────────────────────────────────────────────────

class Site(Base):
    __tablename__ = 'site'
    __table_args__ = (
        PrimaryKeyConstraint('sta', 'ondate'),
    )
    sta      = Column(String(6),  nullable=False)
    ondate   = Column(Integer,    nullable=False)
    offdate  = Column(Integer)
    lat      = Column(Float)
    lon      = Column(Float)
    elev     = Column(Float)
    staname  = Column(String(50))
    statype  = Column(String(4))
    refsta   = Column(String(6))
    dnorth   = Column(Float)
    deast    = Column(Float)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Sitechan ─────────────────────────────────────────────────────────────────

class Sitechan(Base):
    __tablename__ = 'sitechan'
    __table_args__ = (
        PrimaryKeyConstraint('chanid'),
    )
    sta      = Column(String(6))
    chan     = Column(String(8))
    ondate   = Column(Integer)
    chanid   = Column(Integer,    nullable=False)
    offdate  = Column(Integer)
    ctype    = Column(String(4))
    edepth   = Column(Float)
    hang     = Column(Float)
    vang     = Column(Float)
    descrip  = Column(String(50))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Sregion ──────────────────────────────────────────────────────────────────

class Sregion(Base):
    __tablename__ = 'sregion'
    __table_args__ = (
        PrimaryKeyConstraint('srn'),
    )
    srn      = Column(Integer,    nullable=False)
    srname   = Column(String(80))
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Stamag ───────────────────────────────────────────────────────────────────

class Stamag(Base):
    __tablename__ = 'stamag'
    __table_args__ = (
        PrimaryKeyConstraint('magid', 'sta', 'arid'),
    )
    magid       = Column(Integer,    nullable=False)
    ampid       = Column(Integer,    nullable=False)
    sta         = Column(String(6),  nullable=False)
    arid        = Column(Integer,    nullable=False)
    orid        = Column(Integer)
    evid        = Column(Integer)
    phase       = Column(String(8))
    delta       = Column(Float)
    magtype     = Column(String(6))
    magnitude   = Column(Float)
    uncertainty = Column(Float)
    magres      = Column(Float)
    magdef      = Column(String(1))
    mmodel      = Column(String(15))
    auth        = Column(String(20))
    commid      = Column(Integer)
    lddate      = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Wfdisc ───────────────────────────────────────────────────────────────────

class Wfdisc(Base):
    __tablename__ = 'wfdisc'
    __table_args__ = (
        PrimaryKeyConstraint('wfid'),
    )
    sta      = Column(String(6))
    chan     = Column(String(8))
    time     = Column(Float)
    wfid     = Column(Integer,    nullable=False)
    chanid   = Column(Integer)
    jdate    = Column(Integer)
    endtime  = Column(Float)
    nsamp    = Column(Integer)
    samprate = Column(Float)
    calib    = Column(Float)
    calper   = Column(Float)
    instype  = Column(String(6))
    segtype  = Column(String(1))
    datatype = Column(String(2))
    clip     = Column(String(1))
    dir      = Column(String(64))
    dfile    = Column(String(32))
    foff     = Column(Integer)
    commid   = Column(Integer)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)


# ── Wftag ────────────────────────────────────────────────────────────────────

class Wftag(Base):
    __tablename__ = 'wftag'
    __table_args__ = (
        PrimaryKeyConstraint('tagname', 'tagid', 'wfid'),
    )
    tagname  = Column(String(8),  nullable=False)
    tagid    = Column(Integer,    nullable=False)
    wfid     = Column(Integer,    nullable=False)
    lddate   = Column(DateTime,   nullable=False, default=datetime.utcnow)
