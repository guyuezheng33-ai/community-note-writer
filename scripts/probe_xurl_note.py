"""零额度校验写入链路（修正版）：text 含 URL 且 URL 外字符数 <=280。"""
import json
import subprocess

from note_writer.gate import count_chars

XURL = r"C:/Users/Admin/tools/xurl-bin/binary/xurl.exe"
POST_ID = "2135633272290070689"
URL = "https://en.wikipedia.org/wiki/IRIS_Makran"
BODY = ("Iran does not operate an aircraft carrier; its largest vessel is the converted tanker "
        "IRIS Makran, a forward base ship for helicopters and drones, not a carrier for jets.")
TEXT = f"{BODY} {URL}"
print("chars excluding urls:", count_chars(TEXT), "| has url:", "https://" in TEXT)

PAYLOAD = {
    "test_mode": True,
    "post_id": POST_ID,
    "info": {
        "text": TEXT,
        "classification": "misinformed_or_potentially_misleading",
        "misleading_tags": ["manipulated_media"],
        "trustworthy_sources": True,
    },
}
p = subprocess.run([XURL, "-X", "POST", "/2/notes", "-d", json.dumps(PAYLOAD)],
                   text=True, capture_output=True)
print("submit exit", p.returncode)
print("stdout:", p.stdout.strip()[:700])
print("stderr:", p.stderr.strip()[:400])

