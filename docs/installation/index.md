# Installation

OPTARI is designed to run on Windows, macOS and Linux, without external dependencies or complex installation procedures.

## Option A: Standalone executable (recommended for clinical use)

No Python, no terminal, no admin rights required.

1. Download the executable for your operating system:

    [:fontawesome-brands-apple: macOS (Silicon)](https://github.com/Mo-Sc/OPTARI/releases/latest){ .md-button }
    [:fontawesome-brands-windows: Windows](https://github.com/Mo-Sc/OPTARI/releases/latest){ .md-button }
    [:fontawesome-brands-linux: Linux](https://github.com/Mo-Sc/OPTARI/releases/latest){ .md-button }
    [:fontawesome-brands-linux: Linux (GPU)](https://github.com/Mo-Sc/OPTARI/releases/latest){ .md-button }

    Take the GPU version only for a Linux computer with an NVIDIA graphics card, see [GPU support](#gpu-support). Older versions are listed on the [releases page](https://github.com/Mo-Sc/OPTARI/releases).

2. Unpack the downloaded archive and run the `optari-v` file.
3. **On First run only** — your operating system may warn that the app is unverified, since it isn't signed:
      - **Windows**: click **More info** → **Run anyway**.
      - **macOS**: open **System Settings** → **Privacy & Security**, scroll to Security, then click
        **Open Anyway** next to the "optari was blocked" message.
      - **Linux**: Run `chmod +x optari-v...` in the terminal to make the file executable. Also check this [FAQ](../user-guide/faq.md#optari-fails-because-the-qt-platform-plugin-xcb-cant-be-loaded).
4. On first launch, OPTARI downloads its remaining dependencies — make sure your computer is connected to the
   internet. **This can take a few minutes**.
5. Once set up, OPTARI launches automatically. On later runs, just open the same `optari-v` file again.

!!! tip
    To try OPTARI without your own data, download and unzip the [test scans](../developer-guide/contributing.md#test-data) and open the `Study_19` folder.

!!! note
    Pretrained segmentation models are downloaded automatically the first time you run segmentation (see
    [Segmentation](../user-guide/segmentation.md)) — this also requires an internet connection.

    DeepMB reconstruction weights are available
    from the original authors upon reasonable request and don't come with OPTARI by default. If you've been
    provided a download link, they will be downloaded automatically on first run of the reconstruction adapter as
    well.

## Option B: From source (recommended for development)

Installing from source into a Python 3.12 environment (the PATATO binaries OPTARI depends on are only available for 3.12):

```bash
git clone git@github.com:Mo-Sc/OPTARI.git
cd OPTARI
pip install -e .
```

Then launch OPTARI either via its installed entry point:

```bash
optari
```

or as a module:

```bash
python -m optari.launcher
```

See [Contributing](../developer-guide/contributing.md) for detailed information.

## GPU support

DeepMB reconstruction and segmentation can run on an NVIDIA GPU under Linux. Use the **Linux (NVIDIA GPU)** executable (`optari-v...-gpu`). It contains CUDA 12 and cuDNN 9, so it only needs an NVIDIA driver of version 525 or newer and no CUDA installation.

When installing from source, add the `gpu` dependencies: `pip install -e ".[gpu]"`.

## Uninstalling

To remove OPTARI from your computer:

- **Windows**: run `UNINSTALL_WINDOWS.bat`, included next to `optari.exe` in your release download. It runs
  `optari.exe self remove` for you — no manual command needed.
- **macOS**: open Terminal (`Cmd + Space`, then type `Terminal`), drag and drop the `optari-v...` file into the
  Terminal window, type ` self remove` (don't forget the leading space), then press Enter.
- **Linux**: in a terminal next to the file, run `./optari-v... self remove` (with the full file name).

You successfully removed OPTARI from your system.

You can delete the downloaded executable/folder. OPTARI also stores your configuration, presets, downloaded models, and
logs in a `.optari` folder in your home directory. Remove it too if you want a completely clean uninstall (or reset your user settings). See
[Configuration](../configuration/index.md) for more information on the `.optari` folder.
