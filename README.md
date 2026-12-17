# LightSwitch

One switch for every RGB light in the PC: graphics card, RAM, motherboard and anything else
[OpenRGB](https://openrgb.org) can see.

![LightSwitch](icon.png)

## Features
- Big power button: all lights ON or OFF
- Light styles: Rainbow, Color cycle, Breathing, Solid color, with colour swatches, a colour picker and brightness
- Per-device on/off (keep the GPU dark but light the RAM, for example)
- Run on startup, with no admin pop-up (logon task with highest rights)
- Lights after a restart: same as at shutdown / always OFF / always ON
- Night mode: lights OFF and back ON at set times
- Away mode: lights OFF after N minutes without mouse or keyboard, back ON when you return
- Lives in the tray; Ctrl+Alt+L toggles the lights from anywhere
- Desktop shortcut that opens it as administrator without a UAC prompt

## Install
1. Install **OpenRGB 1.1** (portable zip from https://openrgb.org/releases.html).
   The app looks for `D:\Tools\OpenRGB\OpenRGB Windows 64-bit\OpenRGB.exe`; set another path in Settings.
2. For RAM lights install **PawnIO** (https://pawnio.eu) once.
3. Download `LightSwitch.exe` from the latest [release](../../releases), put it somewhere permanent
   (for example `D:\Tools\LightSwitch\`) and run it once. Say Yes to the admin prompt.
   It then adds the desktop shortcut and the startup task by itself.

## বাংলায় সংক্ষেপে
- OpenRGB 1.1 আর PawnIO একবার ইনস্টল করুন।
- Releases থেকে `LightSwitch.exe` নামিয়ে একটা স্থায়ী ফোল্ডারে রাখুন, একবার চালিয়ে Yes দিন।
- এরপর Desktop-এর LightSwitch শর্টকাট দিয়ে খুলবেন, কোনো পপ-আপ আসবে না।

## Build from source
Needs Python 3.12+ on Windows. Run `build.bat`; the exe appears in `dist\`.

Settings and the log are in `%APPDATA%\LightSwitch\`.

## License
MIT. LightSwitch talks to OpenRGB (GPL-2.0) through its SDK server; OpenRGB itself is not included.
