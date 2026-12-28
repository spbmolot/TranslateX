# TranslateX

[![Tests](https://github.com/spbmolot/TranslateX/actions/workflows/tests.yml/badge.svg)](https://github.com/spbmolot/TranslateX/actions/workflows/tests.yml)

[Русский](README.md) · **English**

TranslateX recognizes text in a selected area of the Windows screen and shows the translation on top of the original. Use it for subtitles, game dialogue, and text in programs where it cannot be selected with the mouse. By default the app translates into Russian with Google Translate. The interface is in Russian; the names of buttons and tabs below are given in English with the on-screen Russian label in parentheses.

<!-- TODO: screenshot or GIF of the app at work. Put the file in docs/images/ and insert it here: ![TranslateX translating a screen area](docs/images/demo.gif) -->

## Download for Windows

**TranslateX 1.0.2** for Windows 10 and 11 (x64). Python is already included in the build.

- [Download the installer (.exe)](https://github.com/spbmolot/TranslateX/releases/download/v1.0.2/TranslateX_Setup_1.0.2.exe) — run the file and follow the prompts.
- [Download the portable version (.zip)](https://github.com/spbmolot/TranslateX/releases/download/v1.0.2/TranslateX.zip) — extract the whole archive and open `TranslateX.exe` in the `TranslateX` folder.

### System requirements

- Windows 10 or 11, 64-bit (x64).
- About 530 MB to download the installer or 650 MB for the ZIP archive; the installed app takes more space.
- The installer asks for administrator rights. The portable version runs without installation.
- Internet access is needed for Google Translate and DeepL, and for the first download of the models. Local translators work offline once their models are downloaded.
- A graphics card is not required: recognition and translation run on the CPU. TranslateGemma can use a compatible graphics card.

### Windows SmartScreen warning

TranslateX files are not yet signed with a publisher certificate, so on first launch Windows may show a "Windows protected your PC" window with an unknown publisher. To start the app, click **More info**, then **Run anyway**. Download TranslateX only from the [releases page](https://github.com/spbmolot/TranslateX/releases) of this repository.

## Running from source

Tested on Windows x64 with Python 3.12. Download the sources with **Code → Download ZIP** and extract the archive, or clone the repository with `git clone https://github.com/spbmolot/TranslateX.git`. Open PowerShell in the folder that contains `main.py` and run the commands in order.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-export.txt
.\.venv\Scripts\python.exe scripts\export_onnx.py
.\.venv\Scripts\python.exe main.py
```

The second and third commands are needed once: they download the EasyOCR recognition models and save them in ONNX format to `assets\models\onnx` (needs internet access, about 160 MB on disk). The `torch` and `easyocr` packages from `requirements-export.txt` are used only for this export. The app itself recognizes text with ONNX Runtime, and `torch` is not part of the finished build. The models are already included in the installer and the portable version.

A capture frame appears on launch.

## How to translate a screen area

1. Press **Ctrl+Alt+F8** and select the area with the mouse. You can also drag the existing frame by its top panel and resize it by an edge or a corner.
2. Press **Start** (**Старт**) on the panel or **Ctrl+Alt+F9**. The translation updates as the text in the frame changes. The **Pause** (**Пауза**) and **Stop** (**Стоп**) buttons control the current translation.
3. To bring back a closed frame, click the TranslateX icon in the Windows notification area. Its context menu lets you translate the whole screen, copy the last translation, or quit the app.

**Ctrl+Alt+F10** copies the last translation. Shortcuts are changed in the settings on the **General** (**Общее**) tab: click a field and press the keys you want; Backspace disables the shortcut. The same tab turns on starting TranslateX when you sign in to Windows.

The history button on the panel opens the list of translations. It is kept between launches and can be exported to `.txt` or `.csv`.

## Languages and translators

Click the gear on the panel. Choose the source and target languages on the **Languages** (**Языки**) tab and the translator on the **Translation** (**Перевод**) tab.

> **Auto mode (Авто) does not detect the language automatically.** It recognizes only Latin script (English) and the target language. If the source text is in another language — for example Chinese, Japanese, Korean or Arabic — select it explicitly, otherwise the text is not recognized.

| Translator | How it works |
| --- | --- |
| Google Translate | Sends the recognized text to Google. No API key is needed. |
| DeepL | Sends the recognized text to DeepL. Enter your DeepL API key in the settings. |
| OPUS-MT | Translates on the CPU. Needs a separate model for the chosen language pair in CTranslate2 format. |
| TranslateGemma | Translates locally with llama.cpp on the CPU or a compatible graphics card. Download the model and the engine in the **Local models** (**Локальные модели**) section. |

Text recognition runs on your computer. To work offline, download the recognition models and the models of the chosen local translator in advance. Settings, the log and the translation cache are stored in `%APPDATA%\TranslateX`. The DeepL API key is stored in `config.ini` encrypted by Windows (DPAPI): only your user account on this computer can read it, so after moving `config.ini` to another computer the key has to be entered again.

Once a day the app checks the releases page on GitHub and, if a new version is out, shows "Доступна версия X" ("Version X is available") in the menu and tooltip of the notification-area icon. The new version is not downloaded. To turn the check off, add an `[updates]` section with the line `check = false` to `config.ini`.

Ready-made OPUS-MT models for download from the app are not published yet: instead of a download, the settings show the preparation command. An OPUS-MT model can be prepared from an original Helsinki-NLP model. To do that, install the `transformers` package into the environment. For example, `.\.venv\Scripts\python.exe scripts\convert_opus_mt.py en ru --install` prepares a model for English-to-Russian translation and puts it into the app's standard models folder. [Conversion script](scripts/convert_opus_mt.py)

## Build and tests

The following command builds the app from the environment created above. Run it in the project root. If the recognition models are not in `assets\models\onnx` yet, the script installs `requirements-export.txt` and exports them itself.

```powershell
cmd /c "call .venv\Scripts\activate.bat && build.bat"
```

The script creates `dist\TranslateX\TranslateX.exe` and the portable archive `dist\TranslateX.zip`. To run from the archive, extract it completely and open `TranslateX.exe` in the `TranslateX` folder. If Inno Setup 6 is installed, an installer also appears in `installer\Output`.

To check the sources, install pytest and run the tests. GitHub Actions runs the same tests on Windows on every push to `main` and in every pull request ([tests.yml](.github/workflows/tests.yml)).

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

## Third-party code

The ONNX backend includes EasyOCR 1.7.2 and CRAFT functions for image and text-boundary processing. [EasyOCR license (Apache-2.0)](third_party/EasyOCR-LICENSE.txt) · [CRAFT license (MIT)](third_party/CRAFT-LICENSE.txt)
