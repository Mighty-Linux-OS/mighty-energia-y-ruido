# Mighty Energía y ruido

[**Mighty Linux OS**](https://github.com/Mighty-Linux-OS) · Linux 4 everyone

Aplicación alfa para consultar sensores y administrar perfiles de energía en Debian. Usa GTK 4, libadwaita y power-profiles-daemon.

## Primeros pasos

Explorá la interfaz con lecturas simuladas y sin cambiar el perfil del equipo.

```sh
/usr/bin/python3 app/energy/gui.py --preview
```

Equilibrado es el perfil recomendado. Full Throttle solo se ofrece con hardware compatible, requiere alimentación externa al inicio y solicita refrigeración máxima durante cinco minutos. La compatibilidad depende del modelo y del firmware. La vista previa no valida sensores ni RPM reales.

[Guía de desarrollo](app/energy/README.md) · [Servicio de refrigeración](app/energy/mighty-cooling.service)

## Pruebas

Desde la raíz del proyecto, ejecutá `python3 -m unittest discover -s tests -v`.

## Licencia y responsabilidad

El [código propio](LICENSE) se distribuye bajo la [GPL versión 3 o posterior](COPYING). Los controladores del kernel y los servicios de energía pertenecen al sistema anfitrión.

Mighty es una distribución personal. La instalación y el uso quedan bajo la exclusiva responsabilidad de quien utiliza el software. Se ofrece sin garantías. En la medida permitida por la legislación aplicable, los autores y colaboradores no responden por daños derivados de su uso. Consultá los apartados 15 a 17 de la licencia.
