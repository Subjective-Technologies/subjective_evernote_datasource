import os
import re
import base64
import hashlib
from lxml import etree
from markdownify import markdownify as md
from subjective_abstract_data_source_package import SubjectiveDataSource
from brainboost_data_source_logger_package.BBLogger import BBLogger


class SubjectiveEvernoteDataSource(SubjectiveDataSource):

    def __init__(self, name=None, session=None, dependency_data_sources=None,
                 subscribers=None, params=None):
        super().__init__(
            name=name,
            session=session,
            dependency_data_sources=dependency_data_sources or [],
            subscribers=subscribers,
            params=params
        )
        self.source_folder = self.params.get("source_folder", "")
        self.destination_folder = self.params.get("destination_folder", "")

    def fetch(self):
        if not self.source_folder or not os.path.isdir(self.source_folder):
            raise ValueError(f"Source folder does not exist: {self.source_folder}")
        if not self.destination_folder:
            raise ValueError("Destination folder is required")

        os.makedirs(self.destination_folder, exist_ok=True)

        enex_files = []
        for root, _dirs, files in os.walk(self.source_folder):
            for f in files:
                if f.lower().endswith(".enex"):
                    enex_files.append(os.path.join(root, f))

        if not enex_files:
            BBLogger.log("No .enex files found in source folder")
            return {"notes_exported": 0, "files": []}

        total_notes = 0
        for enex_path in enex_files:
            total_notes += self._count_notes(enex_path)

        self.set_total_items(total_notes)
        self.set_processed_items(0)

        exported_files = []
        for enex_path in enex_files:
            BBLogger.log(f"Processing: {enex_path}")
            results = self._process_enex_file(enex_path)
            exported_files.extend(results)

        self.set_fetch_completed(True)
        BBLogger.log(f"Export complete: {len(exported_files)} notes exported")
        return {"notes_exported": len(exported_files), "files": exported_files}

    def _count_notes(self, enex_path):
        count = 0
        try:
            for event, elem in etree.iterparse(enex_path, events=("end",), tag="note"):
                count += 1
                elem.clear()
        except Exception as e:
            BBLogger.log(f"Error counting notes in {enex_path}: {e}")
        return count

    def _process_enex_file(self, enex_path):
        exported = []
        try:
            for event, note_elem in etree.iterparse(enex_path, events=("end",), tag="note"):
                try:
                    result = self._convert_note(note_elem)
                    if result:
                        exported.append(result)
                except Exception as e:
                    title = "unknown"
                    title_elem = note_elem.find("title")
                    if title_elem is not None and title_elem.text:
                        title = title_elem.text
                    BBLogger.log(f"Error converting note '{title}': {e}")
                finally:
                    self.increment_processed_items()
                    note_elem.clear()
        except Exception as e:
            BBLogger.log(f"Error parsing {enex_path}: {e}")
        return exported

    def _convert_note(self, note_elem):
        title_elem = note_elem.find("title")
        title = title_elem.text.strip() if title_elem is not None and title_elem.text else "Untitled"

        content_elem = note_elem.find("content")
        if content_elem is None or content_elem.text is None:
            return None

        safe_title = self._sanitize_filename(title)
        note_dir = os.path.join(self.destination_folder, safe_title)
        resources_dir = os.path.join(note_dir, "resources")

        resource_map = self._extract_resources(note_elem, resources_dir)

        html_content = content_elem.text
        html_content = self._strip_enml_wrapper(html_content)
        html_content = self._replace_media_tags(html_content, resource_map, safe_title)

        markdown_content = md(html_content, heading_style="ATX", bullets="-")
        markdown_content = self._clean_markdown(markdown_content)

        header = f"# {title}\n\n"
        created_elem = note_elem.find("created")
        updated_elem = note_elem.find("updated")
        if created_elem is not None and created_elem.text:
            header += f"**Created:** {self._format_date(created_elem.text)}\n"
        if updated_elem is not None and updated_elem.text:
            header += f"**Updated:** {self._format_date(updated_elem.text)}\n"

        tag_elems = note_elem.findall("tag")
        if tag_elems:
            tags = [t.text for t in tag_elems if t.text]
            if tags:
                header += f"**Tags:** {', '.join(tags)}\n"

        header += "\n---\n\n"
        full_content = header + markdown_content

        os.makedirs(note_dir, exist_ok=True)
        md_path = os.path.join(note_dir, f"{safe_title}.md")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(full_content)

        return {"title": title, "path": md_path}

    def _extract_resources(self, note_elem, resources_dir):
        resource_map = {}
        resources = note_elem.findall("resource")
        if not resources:
            return resource_map

        os.makedirs(resources_dir, exist_ok=True)

        for resource in resources:
            data_elem = resource.find("data")
            if data_elem is None or data_elem.text is None:
                continue

            encoding = data_elem.get("encoding", "base64")
            if encoding == "base64":
                try:
                    raw_data = base64.b64decode(data_elem.text)
                except Exception:
                    continue
            else:
                continue

            md5_hash = hashlib.md5(raw_data).hexdigest()

            mime_elem = resource.find("mime")
            mime_type = mime_elem.text if mime_elem is not None and mime_elem.text else "application/octet-stream"

            filename_elem = resource.find("resource-attributes/file-name")
            if filename_elem is not None and filename_elem.text:
                filename = filename_elem.text
            else:
                ext = self._mime_to_extension(mime_type)
                filename = f"{md5_hash}{ext}"

            filename = self._sanitize_filename(filename)
            filepath = os.path.join(resources_dir, filename)

            counter = 1
            base, ext = os.path.splitext(filepath)
            while os.path.exists(filepath):
                filepath = f"{base}_{counter}{ext}"
                counter += 1

            with open(filepath, "wb") as f:
                f.write(raw_data)

            resource_map[md5_hash] = {
                "filename": os.path.basename(filepath),
                "mime_type": mime_type,
                "path": filepath
            }

        return resource_map

    def _replace_media_tags(self, html_content, resource_map, note_folder_name):
        def replace_match(match):
            full_tag = match.group(0)
            hash_match = re.search(r'hash="([a-fA-F0-9]+)"', full_tag)
            if not hash_match:
                return ""
            hash_val = hash_match.group(1).lower()

            resource = resource_map.get(hash_val)
            if not resource:
                return ""

            rel_path = f"resources/{resource['filename']}"
            mime = resource["mime_type"]

            if mime.startswith("image/"):
                return f'<img src="{rel_path}" alt="{resource["filename"]}" />'
            else:
                return f'<a href="{rel_path}">{resource["filename"]}</a>'

        result = re.sub(r'<en-media[^>]*/?>', replace_match, html_content)
        return result

    def _strip_enml_wrapper(self, content):
        content = re.sub(r'<\?xml[^>]*\?>', '', content)
        content = re.sub(r'<!DOCTYPE[^>]*>', '', content)
        content = re.sub(r'<en-note[^>]*>', '', content)
        content = re.sub(r'</en-note>', '', content)
        return content.strip()

    def _clean_markdown(self, text):
        text = re.sub(r'\n{3,}', '\n\n', text)
        lines = text.split('\n')
        cleaned = [line.rstrip() for line in lines]
        return '\n'.join(cleaned).strip() + '\n'

    def _sanitize_filename(self, name):
        sanitized = re.sub(r'[<>:"/\\|?*]', '_', name)
        sanitized = sanitized.strip('. ')
        if not sanitized:
            sanitized = "Untitled"
        if len(sanitized) > 200:
            sanitized = sanitized[:200]
        return sanitized

    def _format_date(self, evernote_date):
        try:
            return f"{evernote_date[:4]}-{evernote_date[4:6]}-{evernote_date[6:8]} {evernote_date[9:11]}:{evernote_date[11:13]}:{evernote_date[13:15]}"
        except Exception:
            return evernote_date

    def _mime_to_extension(self, mime_type):
        extensions = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/gif": ".gif",
            "image/svg+xml": ".svg",
            "image/webp": ".webp",
            "image/bmp": ".bmp",
            "audio/mpeg": ".mp3",
            "audio/wav": ".wav",
            "audio/amr": ".amr",
            "video/mp4": ".mp4",
            "application/pdf": ".pdf",
            "application/msword": ".doc",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.ms-excel": ".xls",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "text/plain": ".txt",
            "text/html": ".html",
        }
        return extensions.get(mime_type, ".bin")

    def get_icon(self) -> str:
        icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")
        try:
            with open(icon_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            BBLogger.log(f"Error reading icon file: {e}")
            return '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><rect width="24" height="24" rx="4" fill="#00A82D"/><text x="12" y="17" text-anchor="middle" fill="white" font-size="14" font-weight="bold">E</text></svg>'

    def get_connection_data(self) -> dict:
        return {
            "connection_type": "Custom",
            "fields": [
                {
                    "name": "connection_name",
                    "type": "text",
                    "label": "Connection Name",
                    "required": True,
                    "description": "A friendly name for this Evernote data source"
                },
                {
                    "name": "source_folder",
                    "type": "folder",
                    "label": "Source Folder (.enex files)",
                    "required": True,
                    "description": "Folder containing .enex files to import (scanned recursively)"
                },
                {
                    "name": "destination_folder",
                    "type": "folder",
                    "label": "Destination Folder (Markdown output)",
                    "required": True,
                    "description": "Folder where exported Markdown files and resources will be saved"
                }
            ]
        }
