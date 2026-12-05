from __future__ import annotations

from veupathdb.wdk import WDKRecordType

from veupathdb_mcp.record_fields import ColumnInfo, shown_columns


def test_a_record_type_sent_as_a_map_lists_its_shown_columns() -> None:
    record_type = WDKRecordType.model_validate(
        {
            "urlSegment": "organism",
            "attributesMap": {
                "genecount": {
                    "name": "genecount",
                    "displayName": "Genes",
                    "isDisplayable": True,
                    "columnDataType": "STRING",
                },
                "hidden": {
                    "name": "hidden",
                    "isDisplayable": False,
                    "columnDataType": "STRING",
                },
            },
        }
    )

    assert shown_columns(record_type) == [
        ColumnInfo(name="genecount", display_name="Genes", help="")
    ]
