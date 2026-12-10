"""Read-only quota probe used by scripts/selfcheck.ps1.

Prints a single JSON line with today's UTC cap / used / remaining.
Never writes state, logs, or any file. Kept as a real file (instead of an
inline PowerShell here-string) because native-command argument quoting on
Windows strips the JSON string quotes and breaks the inline version.
"""
import json

from ops import quota


def main() -> None:
    state = quota.load()
    day = quota.utc_day()
    cap = quota.today_cap(state, day)
    used = quota.daily_count(state, day)
    print(json.dumps({"day": day, "cap": cap, "used": used,
                      "remaining": max(0, cap - used)}))


if __name__ == "__main__":
    main()
