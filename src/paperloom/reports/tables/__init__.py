"""Freeze, organize and display the source tables of a local report."""
from .report_tables import MANAGED_TABLE_BLOCK, ReportTables
from .table_organization import organize_tables

__all__ = ["MANAGED_TABLE_BLOCK", "ReportTables", "organize_tables"]
