---
name: computer-use
description: "Operate desktop apps on a selected Windows computer. Use when working through screenshots, mouse and keyboard with computer, computer_batch and computer_apps."
---

# Computer Use

computer moves the user's real mouse and keyboard on the selected computer's desktop. For web pages, prefer the playwright-cli Skill when it can operate the intended browser; it is faster and more reliable than clicking through a browser.

## Workflow

1. If computer_apps is available, `{"action":"list"}` shows displays, running apps and whether the user requires approval per app; add `"query"` to search installed apps. Otherwise take a screenshot of the whole monitor with computer `{"action":"screenshot","view":"display"}`.
2. Only when approval per app is required: computer_apps `{"action":"request","apps":["Notepad"],"reason":"..."}` asks the user and waits for the answer. Name every app the task needs in one request. If computer_apps is unavailable, ask the user to enable it before operating an unapproved app. If the user declines, do not ask again unless they tell you to.
3. If computer_apps is available, `{"action":"open","app":"Notepad"}` brings the app to the front, starting it if needed, and returns a screenshot. Otherwise click the app in the taskbar or Start menu of a display screenshot.
4. Act with computer, one action per call. If computer_batch is available, use it for predictable steps, such as click a field, type, press enter. The steps of a batch return no screenshots in between, so batch only steps that do not depend on what an earlier step shows. A batch that sent input ends with one screenshot; to check fine details, end the batch with a zoom of the area you worked on.
5. Check the screenshot each result returns before the next step. A successful input call means the input was sent; verify that the intended control, color, text or drawing actually changed before building on it. When a call fails after it sent input, its result shows the screen as the input left it.
6. When done, use computer_apps `{"action":"release"}` if available. Otherwise finish your reply, which ends control.

## Screenshots and coordinates

- A coordinate is the pixel where you see the target in the latest screenshot, counted from its top-left corner. Never convert it to screen pixels, add a crop origin or calculate with image sizes: the Tool does that.
- Pass screenshot_id to click in an earlier screenshot, as long as its window has not moved since.
- A screenshot shows the foreground window. Use `{"action":"screenshot","view":"display"}` to see the whole monitor, including the taskbar; add display to choose a monitor. `{"action":"screenshot","view":"window"}` returns to the window. Later screenshots keep the choice.
- zoom shows `region: [x0, y0, x1, y1]` of a screenshot, with x1 and y1 excluded, fresh and in more detail. Use it to read small text or check a detail. It is for looking only: click where you see the target in the screenshot.
- To draw, select with a lasso or follow a curve, send one left_click_drag with path: the left button stays down from the first point to the last, and the pointer moves straight from point to point, so more points make a rounder curve. duration sets how long the movement takes.
- Read positions and colors from the images. Do not analyse screenshot files with scripts.
- Screenshots do not show the mouse pointer, but they show what it causes: hover highlights, tooltips, or an app's own brush or cursor outline. Before the screenshot that checks your work, move the pointer to an empty spot with mouse_move, for example as the last input step of a batch.
- Gray boxes are apps the user has not approved, when the user requires approval per app. Request the app if you need it; input into a gray area is refused.

## Keys and text

- type and key go to the foreground window, wherever the pointer is. Click the field first. The first key action after a click or screenshot is refused if a different window is now in front, including another window of the same app. In a batch, later key actions can follow a dialog opened by earlier keys; check its screenshot before continuing.
- type sends one character at a time (about 25 characters per second). For long text in an editable field, inspect the window and use set_value when the element supports it (set_value replaces the entire field value at once).
- key presses keys or chords: `enter`, `escape`, `tab`, `ctrl+s`, `ctrl+shift+t`, `alt+f4`. Separate several chords with spaces to press them in order.
- On clicks, scrolls and drags, text names modifier keys to hold, such as `shift` or `ctrl`.

## Windows and UI elements

- If several windows of the same app are open, use computer_apps `{"action":"windows"}` and select the intended title by window_id. Add query to filter titles and app names. Pass window_id to computer_apps open or computer screenshot to bring that exact window forward. Input with window_id also activates it; coordinates still refer to its screenshot.
- Use inspect when a screenshot does not tell you which field has focus, what text is selected, or which control to address. It returns text and element_id values without an image. With window_id it reads that window; otherwise it reads the latest window screenshot's target, or the foreground window when none was captured.
- Pass element_id to focus, invoke, set_value (use only the actions inspect lists for that element) or left_click, omitting coordinates. focus moves keyboard focus without clicking; invoke activates the control through UI Automation without moving the pointer (works even if another window covers it); set_value replaces the complete field value at once (an empty string clears it); left_click sends a real click at the element's visible center and is refused if another window covers it. If the app exposes no suitable element action, continue with screenshot coordinates and keyboard input.
- Window and element references belong to the current Session and computer. If a reference expires or its target changes, list windows or inspect again; do not substitute an id from another Session or computer. After an action with an unknown outcome, check the returned screenshot before repeating it.

## Safety

- Never type passwords, keys or other secrets. Ask the user to enter them.
- Ask the user before actions that are hard to undo: deleting, sending, buying, publishing, closing without saving, or changing system settings.
- While you control the computer, a frame around the screens shows it, and the user can stop you at any time with the Stop button or by pressing Esc twice. After a stop, the computer stays off until the user's next message: tell the user what you did and what is left.
- If something unexpected appears, such as a dialog, a login prompt or a warning, take a screenshot and decide from what you see; ask the user when unsure.

## Finish

Save through the app and check the result: the dialog closed, the title shows no unsaved mark, or the file exists. Release the computer if computer_apps is available, then report what you did and what you verified.
