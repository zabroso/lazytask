# lazytask

Monitor de recursos para la terminal con el estilo de **lazydocker** y las dos vistas principales del **Administrador de tareas de Windows**: **Procesos** y **Rendimiento**.

## Instalación (Ubuntu)

```bash
sudo apt install pipx && pipx ensurepath
pipx install ./lazytask            # desde esta carpeta
pipx inject lazytask nvidia-ml-py  # opcional: si tienes GPU NVIDIA
lazytask
```

Sin instalar: `python3 -m venv .venv && .venv/bin/pip install textual psutil && .venv/bin/python lazytask.py`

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
