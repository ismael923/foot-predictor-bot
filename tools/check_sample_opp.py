import json

with open("sample_events.json", encoding="utf-8") as f:
    data = json.load(f)

for k, v in data.items():
    if "opp" in k.lower() or "team" in k.lower():
        print(k, "->", v)
