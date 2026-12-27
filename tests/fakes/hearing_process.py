"""In the place of hearing_worker.py. The name of the file that it is asked about says how it behaves."""

import json
import os
import sys
import time


def say(**words):
    print(json.dumps(words), flush=True)


ask = json.loads(sys.stdin.buffer.readline())
name = os.path.basename(ask["path"])
print("a library talks", flush=True)
if ask["device"] == "auto" and "no_card" not in name:
    say(device="GPU")
    if "crash" in name:
        os._exit(9)
else:
    say(device="CPU")
if "dies" in name:
    print("something broke", file=sys.stderr, flush=True)
    sys.exit(1)
if "refused" in name:
    say(error="開けません。")
elif "endless" in name:
    with open(ask["path"], "w", encoding="ascii") as file:
        file.write(str(os.getpid()))
    say(at=1, of=100)
    time.sleep(60)
else:
    say(reading=0.5)
    say(at=5.0, of=10.0)
    say(seconds=10.0, segments=[[1.0, 2.0, "灯台です。", [[1.0, 2.0, "灯台です。"]]]])
