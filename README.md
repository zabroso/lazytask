# lazytask

Monitor de recursos para la terminal con el estilo de **lazydocker** y las dos vistas principales del **Administrador de tareas de Windows**: **Procesos** y **Rendimiento**.

## Instalación

### Requisitos

- Linux (probado en Ubuntu 24.04)
- Python 3.9 o superior (Ubuntu ya lo trae: `python3 --version`)
- Una terminal con colores y fuente con caracteres Unicode (la de Ubuntu sirve)

### Opción 1: con pipx (recomendada)

`pipx` instala el programa en su propio entorno aislado y deja el comando `lazytask` disponible en cualquier terminal.

```bash
# 1. Instalar pipx (solo la primera vez)
sudo apt update
sudo apt install pipx
pipx ensurepath
# cierra y vuelve a abrir la terminal para que tome el nuevo PATH

# 2. Instalar lazytask desde la carpeta del proyecto
cd lazytask
pipx install .

# 3. (Opcional) Soporte completo para GPU NVIDIA
pipx inject lazytask nvidia-ml-py

# 4. Ejecutar
lazytask
```

Cuando el proyecto esté en GitHub, también se puede instalar directo desde ahí (cambia `zabroso` por tu usuario):

```bash
pipx install git+https://github.com/zabroso/lazytask.git
```

### Opción 2: sin instalar (entorno virtual)

Útil para probarlo o modificar el código.

```bash
cd lazytask
python3 -m venv .venv
.venv/bin/pip install textual psutil
.venv/bin/pip install nvidia-ml-py   # opcional, solo NVIDIA
.venv/bin/python lazytask.py
```

### Ejecutar con sudo

Para ver el uso de disco de procesos de otros usuarios o poder cerrarlos, hace falta root. `sudo` no ve los comandos instalados con pipx en tu usuario, así que pásale la ruta completa:

```bash
sudo "$(which lazytask)"
```

### Opciones de línea de comandos

```bash
lazytask -i 2      # actualizar cada 2 segundos (entre 0.5 y 5)
lazytask --version
```

### Actualizar y desinstalar

```bash
cd lazytask && git pull      # si lo tienes clonado
pipx install --force .       # reinstalar con los cambios

pipx uninstall lazytask      # desinstalar
```

### Problemas comunes

- **`error: externally-managed-environment` al usar `pip install`**: Ubuntu no permite instalar paquetes con pip en el Python del sistema. Usa pipx (opción 1) o un entorno virtual (opción 2).
- **`lazytask: command not found` después de instalar**: ejecuta `pipx ensurepath` y abre una terminal nueva.
- **No aparece la GPU NVIDIA**: comprueba que `nvidia-smi` funcione y ejecuta `pipx inject lazytask nvidia-ml-py`.
- **Se ven cuadros en lugar de bordes o gráficos**: la fuente de la terminal no tiene esos caracteres. Usa una fuente como Ubuntu Mono, DejaVu Sans Mono o una Nerd Font.

## Vistas

**[1] Procesos**: qué está consumiendo CPU, memoria, disco y GPU. Por defecto agrupa los procesos por nombre (como "chrome (18)") y oculta los hilos del kernel.

**[2] Rendimiento**: lista de dispositivos a la izquierda (CPU, memoria, discos, red, GPU) y gráficos en vivo del que elijas, con los datos de detalle.

## Teclas

| Tecla | Acción |
|---|---|
| `tab`, `1`, `2` | cambiar entre Procesos y Rendimiento |
| `↑↓` / `j k` | navegar |
| `enter` | expandir o contraer un grupo |
| `c m d u n i` | ordenar por CPU, memoria, disco, GPU, nombre o PID (repite la tecla para invertir el orden) |
| `/` | filtrar por nombre, PID o usuario (`esc` limpia el filtro) |
| `a` | agrupar o mostrar lista plana |
| `t` | mostrar u ocultar los hilos del kernel |
| `k` / `K` | terminar (SIGTERM) o forzar cierre (SIGKILL), con confirmación |
| `+` / `-` | intervalo de actualización (0.5–5 s) |
| `q` | salir |

## Notas

- El % de CPU por proceso está normalizado al total de núcleos, como en Windows (100% = toda la CPU).
- Para ver la E/S de disco de procesos de otros usuarios o cerrarlos, ejecuta con `sudo`.
- GPU: NVIDIA vía `nvidia-ml-py` (o `nvidia-smi` si no está instalado), incluido el uso y la VRAM por proceso. AMD: uso, VRAM, temperatura y consumo vía sysfs. Intel: solo la frecuencia actual frente a la máxima, como aproximación de la carga (el uso real requiere `intel_gpu_top` con root).
