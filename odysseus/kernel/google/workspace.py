"""Direct Google Drive, Sheets, and Docs REST action dispatch."""
from __future__ import annotations

import base64
import json
import mimetypes
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import quote as urlquote

from ...apps import AppError
from .catalog import (
    DOCS_BASE,
    DRIVE_BASE,
    DRIVE_UPLOAD_BASE,
    SHEETS_BASE,
    _WORKSPACE_EXPORT_MIME,
    _doc_end_index,
    _extract_google_doc_text,
)


def resolve_upload_bytes(backend: Any, args: dict[str, Any]) -> tuple[bytes, str, str]:
    f_upload = args.get("file_to_upload")
    if isinstance(f_upload, dict) and f_upload.get("s3key") in backend._staged_bytes:
        return backend._staged_bytes.pop(f_upload["s3key"])
    if args.get("data_bytes") is not None:
        raw = bytes(args["data_bytes"])
        name = str(args.get("name") or "file.bin")
        mime = str(args.get("mime") or "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        return raw, name, mime
    if args.get("path"):
        p = Path(str(args["path"]))
        return p.read_bytes(), p.name, mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    raise AppError("Upload requires staged file bytes or path.")


def dispatch_drive(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    if slug == "GOOGLEDRIVE_GET_FILE_METADATA":
        fid = str(args.get("fileId") or args.get("file_id") or "").strip()
        fields = str(args.get("fields") or "id,name,mimeType,parents,trashed,webViewLink")
        return backend._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"fields": fields})

    if slug in ("GOOGLEDRIVE_FIND_FILE", "GOOGLEDRIVE_LIST_FILES"):
        params: dict[str, Any] = {"pageSize": int(args.get("pageSize") or args.get("page_size") or 50)}
        q_parts: list[str] = ["trashed = false"]
        if args.get("q"):
            q_parts.append(f"({args['q']})")
        if args.get("name"):
            escaped = str(args["name"]).replace("\\", "\\\\").replace("'", "\\'")
            q_parts.append(f"name contains '{escaped}'")
        parent = args.get("folder_id") or args.get("folder_to_upload_to")
        if parent:
            escaped_p = str(parent).replace("'", "")
            q_parts.append(f"'{escaped_p}' in parents")
        params["q"] = " and ".join(q_parts)
        params["fields"] = str(args.get("fields") or "files(id,name,mimeType,parents,webViewLink,modifiedTime)")
        return backend._req("GET", f"{DRIVE_BASE}/files", tok, params=params)

    if slug == "GOOGLEDRIVE_CREATE_FOLDER":
        name = str(args.get("name") or "").strip()
        if not name:
            raise AppError("GOOGLEDRIVE_CREATE_FOLDER requires name.")
        body: dict[str, Any] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        parent = args.get("parent_id") or args.get("folder_id") or args.get("folder_to_upload_to")
        if parent:
            body["parents"] = [str(parent)]
        return backend._req(
            "POST",
            f"{DRIVE_BASE}/files",
            tok,
            params={"fields": "id,name,mimeType,parents,webViewLink"},
            json=body,
        )

    if slug == "GOOGLEDRIVE_DOWNLOAD_FILE":
        fid = str(args.get("fileId") or args.get("file_id") or "").strip()
        if not fid:
            raise AppError("GOOGLEDRIVE_DOWNLOAD_FILE requires fileId.")
        meta = backend._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"fields": "id,name,mimeType,size"})
        mime = str(meta.get("mimeType") or "")
        export_mime = str(args.get("exportMimeType") or "") or _WORKSPACE_EXPORT_MIME.get(mime, "")
        if export_mime:
            content = backend._req("GET", f"{DRIVE_BASE}/files/{fid}/export", tok, params={"mimeType": export_mime})
        else:
            content = backend._req("GET", f"{DRIVE_BASE}/files/{fid}", tok, params={"alt": "media"})
        if isinstance(content, (dict, list)):
            text = json.dumps(content, ensure_ascii=False, indent=2)
            return {"id": fid, "name": meta.get("name", ""), "mimeType": export_mime or mime, "content": text[:200_000]}
        raw_bytes = content.encode("utf-8", errors="replace") if isinstance(content, str) else bytes(content or b"")
        if len(raw_bytes) > 2_000_000:
            raise AppError(f"Drive file {meta.get('name') or fid} is larger than 2 MB ({len(raw_bytes)} bytes).")
        eff_mime = export_mime or mime
        if isinstance(content, str) or eff_mime.startswith("text/") or eff_mime in ("application/json", "application/xml", "text/csv"):
            text = content if isinstance(content, str) else raw_bytes.decode("utf-8", errors="replace")
            return {"id": fid, "name": meta.get("name", ""), "mimeType": eff_mime, "content": text[:200_000]}
        return {
            "id": fid,
            "name": meta.get("name", ""),
            "mimeType": eff_mime,
            "size": len(raw_bytes),
            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
        }

    if slug in ("GOOGLEDRIVE_UPLOAD_FILE", "GOOGLEDRIVE_RESUMABLE_UPLOAD", "GOOGLEDRIVE_UPDATE_FILE_CONTENT"):
        raw_bytes, name, mime = resolve_upload_bytes(backend, args)
        meta_arg = args.get("metadata")
        if isinstance(meta_arg, dict) and meta_arg.get("name"):
            name = str(meta_arg["name"])
        if slug == "GOOGLEDRIVE_UPDATE_FILE_CONTENT":
            fid = str(args.get("fileId") or args.get("file_id") or "").strip()
            if not fid:
                raise AppError("GOOGLEDRIVE_UPDATE_FILE_CONTENT requires fileId.")
            return backend._req(
                "PATCH",
                f"{DRIVE_UPLOAD_BASE}/files/{fid}",
                tok,
                params={"uploadType": "media", "fields": "id,name,mimeType,parents,webViewLink"},
                headers={"Content-Type": mime},
                content=raw_bytes,
            )
        meta: dict[str, Any] = {"name": name}
        parent = args.get("folder_id") or args.get("parent_id") or args.get("folder_to_upload_to")
        if parent:
            meta["parents"] = [str(parent)]
        boundary = "ody_" + secrets.token_hex(8)
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            + json.dumps(meta)
            + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
        ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return backend._req(
            "POST",
            f"{DRIVE_UPLOAD_BASE}/files",
            tok,
            params={"uploadType": "multipart", "fields": "id,name,mimeType,parents,webViewLink"},
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            content=body,
        )

    raise AppError(f"Unsupported direct Google action: {slug}")


def dispatch_sheets(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    if slug == "GOOGLESHEETS_CREATE_GOOGLE_SHEET1":
        title = str(args.get("title") or "Untitled Spreadsheet").strip()
        return backend._req("POST", SHEETS_BASE, tok, json={"properties": {"title": title}})

    sid = str(args.get("spreadsheet_id") or args.get("spreadsheetId") or "").strip()
    if not sid:
        raise AppError(f"{slug} requires spreadsheet_id.")

    if slug == "GOOGLESHEETS_GET_SPREADSHEET_INFO":
        fields = str(args.get("fields") or "spreadsheetId,properties.title,sheets.properties(sheetId,title,index)")
        return backend._req("GET", f"{SHEETS_BASE}/{sid}", tok, params={"fields": fields})

    if slug == "GOOGLESHEETS_VALUES_GET":
        rng = str(args.get("range") or args.get("ranges") or "A1:Z100").strip()
        return backend._req("GET", f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}", tok)

    if slug == "GOOGLESHEETS_BATCH_GET":
        raw_ranges = args.get("ranges") or []
        ranges = [str(r) for r in raw_ranges] if isinstance(raw_ranges, (list, tuple)) else [str(raw_ranges)]
        return backend._req("GET", f"{SHEETS_BASE}/{sid}/values:batchGet", tok, params=[("ranges", r) for r in ranges])

    if slug == "GOOGLESHEETS_VALUES_UPDATE":
        rng = str(args.get("range") or "").strip()
        if not rng:
            raise AppError("GOOGLESHEETS_VALUES_UPDATE requires range.")
        opt = str(args.get("valueInputOption") or args.get("value_input_option") or "USER_ENTERED")
        return backend._req(
            "PUT",
            f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}",
            tok,
            params={"valueInputOption": opt},
            json={"values": list(args.get("values") or [])},
        )

    if slug == "GOOGLESHEETS_SPREADSHEETS_VALUES_APPEND":
        rng = str(args.get("range") or "Sheet1").strip()
        opt = str(args.get("valueInputOption") or args.get("value_input_option") or "USER_ENTERED")
        ins = str(args.get("insertDataOption") or args.get("insert_data_option") or "INSERT_ROWS")
        return backend._req(
            "POST",
            f"{SHEETS_BASE}/{sid}/values/{urlquote(rng, safe='!:')}:append",
            tok,
            params={"valueInputOption": opt, "insertDataOption": ins},
            json={"values": list(args.get("values") or [])},
        )

    raise AppError(f"Unsupported direct Google action: {slug}")


def dispatch_docs(backend: Any, slug: str, args: dict[str, Any], tok: str) -> Any:
    if slug == "GOOGLEDOCS_CREATE_DOCUMENT":
        title = str(args.get("title") or "Untitled Document").strip()
        created = backend._req("POST", DOCS_BASE, tok, json={"title": title})
        init_text = str(args.get("text") or "")
        doc_id = str(created.get("documentId") or "").strip()
        if init_text and doc_id:
            backend._req(
                "POST",
                f"{DOCS_BASE}/{doc_id}:batchUpdate",
                tok,
                json={"requests": [{"insertText": {"location": {"index": 1}, "text": init_text}}]},
            )
        return created

    doc_id = str(args.get("document_id") or args.get("documentId") or "").strip()
    if not doc_id:
        raise AppError(f"{slug} requires document_id.")

    if slug == "GOOGLEDOCS_GET_DOCUMENT_BY_ID":
        raw = backend._req("GET", f"{DOCS_BASE}/{doc_id}", tok)
        return {
            "documentId": str(raw.get("documentId") or doc_id),
            "title": str(raw.get("title") or ""),
            "revisionId": str(raw.get("revisionId") or ""),
            "text": _extract_google_doc_text(raw),
        }

    if slug in ("GOOGLEDOCS_APPEND_TEXT", "GOOGLEDOCS_INSERT_TEXT"):
        text = str(args.get("text") or "")
        if not text:
            raise AppError(f"{slug} requires non-empty text.")
        if slug == "GOOGLEDOCS_INSERT_TEXT" and args.get("index") is not None:
            idx = max(1, int(args["index"]))
        else:
            doc = backend._req("GET", f"{DOCS_BASE}/{doc_id}", tok)
            idx = _doc_end_index(doc)
        return backend._req(
            "POST",
            f"{DOCS_BASE}/{doc_id}:batchUpdate",
            tok,
            json={"requests": [{"insertText": {"location": {"index": idx}, "text": text}}]},
        )

    raise AppError(f"Unsupported direct Google action: {slug}")
