"""Totals of the proxy's traffic log and the server's load, for /admin/stats.

Written every minute by tools/monitor/traffic_stats.py on the server; the API only reads them.
Totals only: no address, no user and nothing that links a request to a person.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import BigInteger, Date, DateTime, Float, Integer, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class TrafficHour(Base):
    __tablename__ = "traffic_hours"

    hour: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    source: Mapped[str] = mapped_column(Text, primary_key=True)  # android, ios, website, bot...
    requests: Mapped[int] = mapped_column(Integer, nullable=False)
    errors: Mapped[int] = mapped_column(Integer, nullable=False)  # answered 5xx
    downloads: Mapped[int] = mapped_column(Integer, nullable=False)  # whole books sent
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # requests by time taken (traffic_stats.BOUNDS), without downloads and AI answers
    times: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)


class TrafficPeople(Base):
    __tablename__ = "traffic_people"

    day: Mapped[dt.date] = mapped_column(Date, primary_key=True)  # UTC
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    people: Mapped[int] = mapped_column(Integer, nullable=False)  # distinct addresses


class TrafficError(Base):
    __tablename__ = "traffic_errors"

    hour: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    route: Mapped[str] = mapped_column(Text, primary_key=True)  # "GET /api/books/:id/download"
    status: Mapped[int] = mapped_column(Integer, primary_key=True)
    n: Mapped[int] = mapped_column(Integer, nullable=False)


class BookDownloads(Base):
    __tablename__ = "book_downloads"

    day: Mapped[dt.date] = mapped_column(Date, primary_key=True)  # UTC
    # no foreign key: the log may name a book that was deleted since
    book_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    downloads: Mapped[int] = mapped_column(Integer, nullable=False)
    people: Mapped[int] = mapped_column(Integer, nullable=False)


class ServerSample(Base):
    __tablename__ = "server_samples"

    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    cpu: Mapped[float] = mapped_column(Float, nullable=False)  # % of all cores in use
    steal: Mapped[float] = mapped_column(Float, nullable=False)  # % the host held back
    memory: Mapped[float] = mapped_column(Float, nullable=False)  # % used
    disk: Mapped[float] = mapped_column(Float, nullable=False)  # % used
    disk_free: Mapped[int] = mapped_column(BigInteger, nullable=False)  # bytes
