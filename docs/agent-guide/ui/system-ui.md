# The system's UI on a screen

*`quern://guide/ui/system-ui` -- part of `quern://guide/ui` in the Quern agent guide. Start from `quern://guide`.*

Not everything a screen read shows is the app's. The keyboard, a permission prompt, the status and navigation bars and SpringBoard's screens are drawn by the system. A problem in one of them isn't the app's bug, so don't report it as one. `get_screen_summary` marks them where the device can tell:

- **On each element:** an entry in `interactive_elements` that is the system's carries `"from": "keyboard"` or `"from": "system"`. The app's own elements carry no `from`.
- **On the summary:** a `system_ui` field, and the same words at the end of `summary`:
  - `keyboard: true` when the keyboard is up.
  - `alert` when a system alert is in front, with its `title` and `buttons`; on Android also its `package`. Answer it, by tapping one of its buttons, before you go on with the app.
  - `front` on a simulator when SpringBoard is in front instead of an app: the home screen, Notification Center, Control Center or the lock screen. If you expected the app, it isn't in front; launch it again.

The keyboard's keys are listed after the app's own controls, so a long list cut to `max_elements` keeps the app's.

What each device can tell:

- **iOS simulator:** the keyboard, by its keys (`shift`, `delete`, `space`...) and its first-use "Speed up your typing" sheet (English only), and SpringBoard, by the process the read came from. A permission alert is SpringBoard's: while one is up, the read holds the alert alone and nothing of the app.
- **Android:** by each element's package. The keyboard is the phone's default input method, or any package naming `inputmethod`. The system bars are `com.android.systemui`. A permission prompt comes from the package installer or the permission controller, and the system's own dialogs ("isn't responding") from `android`.
- **A physical iPhone, or a read through WebDriverAgent:** only the keyboard can be marked, by its keys or its first-use sheet. Nothing else is, so a missing `from` there doesn't mean the element is the app's.

The accessibility check (`quern://guide/ui/accessibility`) leaves out the same elements, so a system alert's buttons or the keyboard's keys aren't reported as the app's accessibility problems.
