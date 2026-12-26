"""Exercise the deployed UI with real API responses in an isolated Chrome profile."""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

import websockets


async def exercise(endpoint, app_port):
    async with websockets.connect(endpoint, max_size=4 * 1024 * 1024) as socket:
        sequence = 0

        async def call(method, params):
            nonlocal sequence
            sequence += 1
            await socket.send(
                json.dumps({"id": sequence, "method": method, "params": params})
            )
            while True:
                result = json.loads(await socket.recv())
                if result.get("id") == sequence:
                    if "error" in result:
                        raise RuntimeError(result["error"])
                    return result["result"]

        await call("Page.navigate", {"url": f"http://127.0.0.1:{app_port}/"})
        for _ in range(100):
            state = await call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "document.querySelector('#repos button')?.textContent"
                    ),
                    "returnByValue": True,
                },
            )
            if state["result"].get("value"):
                break
            await asyncio.sleep(0.2)
        else:
            raise RuntimeError("No repository appeared in the deployed workspace")
        code = """
        (async () => {
          const wait = async test => {
            for (let i=0; i<1200; i++) {
              if (test()) return;
              await new Promise(r=>setTimeout(r,100));
            }
            throw Error('UI timed out: '+document.querySelector('#notice').textContent);
          };
          const repo = [...document.querySelectorAll('#repos button')]
            .find(b=>b.title==='https://github.com/pypa/sampleproject');
          if (!repo) throw Error('Run smoke.py --sample first');
          repo.click();
          document.querySelector('#search').click();
          document.querySelector('#input').value='add_one';
          document.querySelector('#send').click();
          await wait(()=>document.querySelector('#history details pre'));
          if (!document.querySelector('#history').textContent.includes('add_one'))
            throw Error('Missing expected function');
          document.querySelector('#ask').click();
          document.querySelector('#input').value='What does add_one return?';
          document.querySelector('#send').click();
          await wait(()=>document.querySelector('#history .ref'));
          document.querySelector('#history .ref').click();
          await wait(()=>document.querySelector('#history details[open] pre'));
          if (!document.querySelector('#history details[open] a')?.href.startsWith(
            'https://github.com/pypa/sampleproject/'))
              throw Error('Invalid source link');
          return document.querySelector('#history').textContent;
        })()
        """
        result = await call(
            "Runtime.evaluate",
            {
                "expression": code,
                "awaitPromise": True,
                "returnByValue": True,
            },
        )
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        print(json.dumps({"browser": "passed", "result": result["result"]["value"]}))


def main(port):
    browser = shutil.which("google-chrome") or shutil.which("chromium")
    if not browser:
        browser = "C:/Program Files/Google/Chrome/Application/chrome.exe"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        process = subprocess.Popen(
            [
                browser,
                "--headless",
                "--no-first-run",
                "--remote-debugging-port=0",
                f"--user-data-dir={profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            active = Path(profile, "DevToolsActivePort")
            for _ in range(100):
                if active.exists():
                    break
                time.sleep(0.1)
            debug_port = active.read_text().splitlines()[0]
            request = Request(f"http://127.0.0.1:{debug_port}/json/new", method="PUT")
            with urlopen(request) as response:
                target = json.load(response)
            asyncio.run(exercise(target["webSocketDebuggerUrl"], port))
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    main(parser.parse_args().port)
