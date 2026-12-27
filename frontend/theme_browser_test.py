"""Opt-in hosted workspace theme smoke using the existing synthetic OAuth browser.

Run: python -m frontend.theme_browser_test
No production service, real OAuth credential, model or database is used.
"""

import asyncio
import json

import websockets

from docker import auth_browser_smoke as smoke

_CONTRAST = r"""(() => {
  const rgb = s => s.match(/[\d.]+/g).map(Number).slice(0,3);
  const luminance = c => c.map(x => {
    x/=255; return x<=.04045 ? x/12.92 : ((x+.055)/1.055)**2.4;
  }).reduce((sum,x,i) => sum+x*[.2126,.7152,.0722][i],0);
  const background = el => {
    for (;el;el=el.parentElement) {
      const s=getComputedStyle(el).backgroundColor;
      if(s!=='rgba(0, 0, 0, 0)' && s!=='transparent') return s;
    }
    return 'rgb(255,255,255)';
  };
  const selectors = document.querySelector('.sign-in-card') ? [
    'body', '.brand', '.badge', '#theme-toggle', '#sign-in-title',
    '.sign-in-card p', '.sign-in-link', '.auth-note', 'footer'
  ] : [
    'body', '#sidebar .label', '#sidebar #reload', '#sidebar a',
    '#repos [aria-current=true]', '#toolbar .tabs button[aria-pressed=true]',
    '#theme-toggle', '#input', '#send'
  ];
  const contrast = (fg,bg) => {
    const a=luminance(rgb(fg)), b=luminance(rgb(bg));
    return Math.round((Math.max(a,b)+.05)/(Math.min(a,b)+.05)*100)/100;
  };
  return selectors.map(sel => {
    const el=document.querySelector(sel);
    if(!el) throw Error('Missing theme surface: '+sel);
    return {sel,ratio:contrast(getComputedStyle(el).color,background(el))};
  });
})()"""


async def browser_checks(endpoint, fixture, auth):
    async with websockets.connect(endpoint, max_size=4 * 1024 * 1024) as ws:
        sequence = 0

        async def call(method, params):
            nonlocal sequence
            sequence += 1
            await ws.send(
                json.dumps({"id": sequence, "method": method, "params": params})
            )
            while True:
                result = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                if result.get("id") == sequence:
                    if "error" in result:
                        raise RuntimeError(f"CDP {method} failed")
                    return result["result"]

        async def evaluate(js):
            data = await call(
                "Runtime.evaluate", {"expression": js, "returnByValue": True}
            )
            if "exceptionDetails" in data:
                raise RuntimeError("Browser evaluation failed")
            return data["result"].get("value")

        async def wait(js):
            for _ in range(150):
                try:
                    if await evaluate(js):
                        return
                except RuntimeError:
                    # The JavaScript execution context can disappear on navigation.
                    pass
                await asyncio.sleep(0.1)
            raise RuntimeError(f"Theme browser timed out: {js}")

        async def system(theme):
            await call(
                "Emulation.setEmulatedMedia",
                {"features": [{"name": "prefers-color-scheme", "value": theme}]},
            )

        async def workspace(theme):
            await wait(
                "location.pathname==='/' && !!document.querySelector('#repos button')"
                " && !document.querySelector('#reload').disabled"
                " && document.documentElement.dataset.theme===" + json.dumps(theme)
            )
            assert (
                await evaluate(
                    "document.querySelector('#theme-toggle').getAttribute('aria-pressed')"
                )
                == str(theme == "dark").lower()
            )
            assert await evaluate(
                "document.querySelector('#theme-toggle').tagName"
            ) == ("BUTTON")
            assert (
                await evaluate(
                    "document.querySelector('#theme-toggle').getAttribute('aria-label')"
                )
                == "Dark mode"
            )

        async def sign_in(theme):
            await wait(
                "location.pathname==='/auth/sign-in' && !!document.querySelector('a')"
                " && document.documentElement.dataset.theme===" + json.dumps(theme)
            )
            assert (
                await evaluate(
                    "document.querySelector('#theme-toggle').getAttribute('aria-pressed')"
                )
                == str(theme == "dark").lower()
            )
            # Verify the hash-authorized CSS actually applied, not just the HTML.
            assert (
                await evaluate(
                    "getComputedStyle(document.querySelector('.sign-in-card')).borderRadius"
                )
                == "24px"
            )
            assert await evaluate(
                "getComputedStyle(document.body).fontFamily.includes('Segoe UI')"
            )
            assert (
                await evaluate(
                    "getComputedStyle(document.querySelector('.sign-in-link')).display"
                )
                == "flex"
            )

        async def reload(theme, *, signing_in=False):
            started = await evaluate("performance.timeOrigin")
            await call("Page.reload", {"ignoreCache": True})
            # Do not accidentally validate the old document before the reload.
            await wait(f"performance.timeOrigin!=={started}")
            await (sign_in(theme) if signing_in else workspace(theme))

        await system("dark")
        await call("Page.navigate", {"url": smoke.ORIGIN + "/"})
        await sign_in("dark")
        assert await evaluate("localStorage.getItem('atlas.theme')===null")
        signin_dark = await evaluate(_CONTRAST)
        assert all(x["ratio"] >= 4.5 for x in signin_dark), signin_dark
        await evaluate("document.querySelector('#theme-toggle').click()")
        await sign_in("light")
        assert await evaluate("localStorage.getItem('atlas.theme')") == "light"
        signin_light = await evaluate(_CONTRAST)
        assert all(x["ratio"] >= 4.5 for x in signin_light), signin_light
        await reload("light", signing_in=True)
        await evaluate("document.querySelector('.sign-in-link').click()")
        await wait("!!document.querySelector('#choose-admin')")
        await evaluate("document.querySelector('#choose-admin').click()")
        await workspace("light")  # Same origin preference follows OAuth.
        light = await evaluate(_CONTRAST)
        assert all(x["ratio"] >= 4.5 for x in light), light

        # Revisiting the sign-in URL with a valid session redirects to workspace.
        started = await evaluate("performance.timeOrigin")
        await call("Page.navigate", {"url": smoke.ORIGIN + "/auth/sign-in"})
        await wait(f"performance.timeOrigin!=={started}")
        await workspace("light")
        await evaluate("document.querySelector('#theme-toggle').focus()")
        await call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyDown",
                "key": "Enter",
                "code": "Enter",
                "text": "\r",
                "unmodifiedText": "\r",
                "windowsVirtualKeyCode": 13,
            },
        )
        await call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
            },
        )
        await workspace("dark")
        assert await evaluate("localStorage.getItem('atlas.theme')") == "dark"
        dark = await evaluate(_CONTRAST)
        assert all(x["ratio"] >= 4.5 for x in dark), dark
        await system("light")
        await reload("dark")  # Explicit selection beats the system.
        await call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": False},
        )
        assert await evaluate(
            "document.querySelector('#theme-toggle').getBoundingClientRect().width>0"
            " && document.body.scrollWidth<=document.body.clientWidth"
        )
        await evaluate("localStorage.removeItem('atlas.theme')")
        await reload("light")
        await system("dark")
        await workspace("dark")
        assert await evaluate("localStorage.getItem('atlas.theme')===null")
        await evaluate("document.querySelector('#theme-toggle').click()")
        await workspace("light")
        await call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 844, "deviceScaleFactor": 1, "mobile": False},
        )
        await wait(
            "document.querySelector('#logout').getBoundingClientRect().width > 0"
        )
        await evaluate("document.querySelector('#logout').click()")
        await sign_in("light")
        assert not fixture.sessions
        await call(
            "Emulation.setDeviceMetricsOverride",
            {"width": 320, "height": 568, "deviceScaleFactor": 1, "mobile": False},
        )
        assert await evaluate(
            "document.querySelector('.sign-in-card').getBoundingClientRect().width>0"
            " && document.body.scrollWidth<=document.body.clientWidth"
        )
        await evaluate("document.querySelector('.sign-in-link').click()")
        await wait("!!document.querySelector('#choose-uninvited')")
        await evaluate("document.querySelector('#choose-uninvited').click()")
        await wait(
            "location.pathname==='/auth/callback'"
            " && !!document.querySelector('[role=alert]')"
            " && document.documentElement.dataset.theme==='light'"
        )
        assert (
            await evaluate(
                "getComputedStyle(document.querySelector('.sign-in-card')).borderRadius"
            )
            == "24px"
        )
        assert not fixture.sessions

        print(
            json.dumps(
                {
                    "browser": "theme passed",
                    "dark_min_contrast": min(x["ratio"] for x in dark),
                    "light_min_contrast": min(x["ratio"] for x in light),
                    "signin_dark_min_contrast": min(x["ratio"] for x in signin_dark),
                    "signin_light_min_contrast": min(x["ratio"] for x in signin_light),
                    "signin_theme_survives_oauth_and_logout": True,
                    "valid_session_redirect": True,
                    "styled_uninvited_failure": True,
                    "keyboard": True,
                    "reload": True,
                    "system_follow": True,
                    "mobile_390": True,
                }
            )
        )


if __name__ == "__main__":
    smoke.browser_checks = browser_checks
    smoke.main()
