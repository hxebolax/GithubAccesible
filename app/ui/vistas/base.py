"""Marco común de las vistas de lista: columnas, carga por páginas, acciones y teclas.

Casi todo en GitHub es «una lista de cosas sobre las que hacer algo»:
repositorios, issues, pull requests, ejecuciones de Actions, releases,
ramas, notificaciones... Cada una se describe con una ``DefinicionVista``
(columnas, cómo se carga, qué acciones tiene) y ``PanelLista`` la muestra de
forma idéntica y accesible:

- Etiqueta creada ANTES de la lista (el lector la anuncia como nombre).
- ``ListaAccesible``: lectura por columnas configurable (fila, cabecera,
  contenido) con Izquierda y Derecha o Ctrl+número, texto íntegro de celdas.
- Carga en segundo plano (la interfaz nunca se congela) con anuncio del total.
- Más páginas automáticamente al llegar al final, sin mover el foco.
- Acciones en el menú contextual (Aplicaciones o Mayús+F10) y en el menú
  «Acciones» de la ventana, con sus atajos visibles.
- Filtro rápido (Ctrl+F), copiar fila (Ctrl+C), copiar enlace (Ctrl+Mayús+C),
  abrir en el navegador (Ctrl+B), detalles (Ctrl+I), actualizar (F5).
- Columnas visibles y su orden, configurables por vista en Preferencias.
- Actualización silenciosa (``actualizar_en_silencio``): vuelve a pedir las páginas ya
  cargadas sin anunciar nada, sin repintar si no cambió y sin perder el elemento enfocado.
  La usa la ventana principal para que las secciones se pongan al día solas (incidencias
  #14 y #16).
"""

from __future__ import annotations

import builtins
import logging
import re
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import wx

from app.ui.accesibilidad.composicion import PreferenciasLectura
from app.ui.accesibilidad.lista import ListaAccesible
from app.ui.accesibilidad.teclado import copiar_texto, vincular_menu_contextual

log = logging.getLogger(__name__)


def _(texto: str) -> str:
	traducir = getattr(builtins, "_", None)
	return traducir(texto) if callable(traducir) else texto


# ════════════════════════════════════════════════════════════════════════════
# Descriptores
# ════════════════════════════════════════════════════════════════════════════


@dataclass
class Columna:
	"""Una columna de una vista.

	:param id: identificador estable (se guarda en Preferencias).
	:param titulo: cabecera visible y lo que se anuncia al leer la columna.
	:param valor: función ``(elemento, contexto) -> str``.
	:param ancho: ancho inicial en píxeles (se escala con el DPI).
	:param visible: si se muestra cuando la persona no ha configurado nada.
	:param orden: ``(elemento) -> valor`` para ordenar por esta columna. Casi nunca hace
		falta: por defecto se ordena por el texto de la columna calculado en
		``formato.modo_orden()`` (fechas, números y tamaños por su valor real) y con
		orden natural (2 antes que 10).
	"""

	id: str
	titulo: str
	valor: Callable[[Any, Any], str]
	ancho: int = 150
	visible: bool = True
	orden: Callable[[Any], Any] | None = None


@dataclass
class Accion:
	"""Una acción sobre la vista o sobre el elemento elegido.

	:param etiqueta: texto del menú con ``&``.
	:param funcion: ``(panel, elemento) -> None``; ``elemento`` es ``None`` si no requiere.
	:param atajo: texto del atajo para el menú («Ctrl+N», «Supr», «F2»...).
	:param requiere_elemento: solo se ofrece si hay un elemento elegido.
	:param disponible: ``(panel, elemento) -> bool`` para ocultarla cuando no procede.
	:param separador_antes: dibuja un separador antes en el menú.
	"""

	etiqueta: str
	funcion: Callable[[Any, Any], None]
	atajo: str = ""
	requiere_elemento: bool = True
	disponible: Callable[[Any, Any], bool] | None = None
	separador_antes: bool = False
	ayuda: str = ""


@dataclass
class DefinicionVista:
	"""Describe una vista de lista.

	:param id: identificador estable (columnas en Preferencias, registro).
	:param titulo: nombre visible de la vista; es también la etiqueta de la lista.
	:param columnas: columnas posibles.
	:param cargar: ``(api, pagina, panel) -> list | Pagina``. Se ejecuta en un hilo.
	:param activar: qué hace Intro sobre un elemento (``(panel, elemento)``).
	:param acciones: acciones propias de la vista.
	:param texto_vacio: lo que se dice si no hay elementos.
	:param url: ``(elemento) -> str`` con el enlace web del elemento.
	:param detalle: ``(elemento, contexto) -> str`` con todos los datos para Ctrl+I.
	:param paginada: si al llegar al final se piden más páginas.
	:param texto_busqueda: ``(elemento) -> str`` para el filtro rápido (por defecto, las columnas).
	:param al_cambiar: ``(panel) -> None`` tras cargar, quitar o sustituir elementos
		(por ejemplo, para que el contador de notificaciones no se quede atrás).
	"""

	id: str
	titulo: str
	columnas: list[Columna]
	cargar: Callable[[Any, int, Any], Any]
	activar: Callable[[Any, Any], None] | None = None
	acciones: list[Accion] = field(default_factory=list)
	texto_vacio: str = ""
	url: Callable[[Any], str] | None = None
	detalle: Callable[[Any, Any], str] | None = None
	paginada: bool = True
	texto_busqueda: Callable[[Any], str] | None = None
	sonido_carga: bool = True
	requiere_sesion: bool = True
	al_cambiar: Callable[[Any], None] | None = None
	#: ``(api, elementos, ids_de_columnas_visibles) -> None``: completa los elementos recién cargados
	#: (en el mismo hilo que ``cargar``) con datos que la lista de GitHub no trae, solo si hacen falta.
	completar: Callable[[Any, list, set[str]], None] | None = None

	def columnas_visibles(self, config: Any) -> list[Columna]:
		"""Columnas según Preferencias (orden y visibilidad) o las de por defecto."""
		elegidas = (config.obtener("listas.columnas", {}) or {}).get(self.id) if config else None
		por_id = {c.id: c for c in self.columnas}
		if elegidas:
			lista = [por_id[i] for i in elegidas if i in por_id]
			if lista:
				return lista
		return [c for c in self.columnas if c.visible] or self.columnas[:1]


_RE_NUMEROS = re.compile(r"(\d+)")

#: Páginas que, como mucho, vuelve a pedir la actualización automática (incidencia #16). Las que
#: no cambian llegan como 304 y no gastan límite, pero cada una es una petición más por vuelta:
#: con 100 por página son mil elementos, y de ahí en adelante se queda lo que ya había.
MAXIMO_PAGINAS_EN_SILENCIO = 10


def clave_natural(texto: str) -> tuple:
	"""Clave de orden «natural»: sin distinguir mayúsculas y con los números por su valor
	(«issue 2» antes que «issue 10»). Vacía si el texto está vacío."""
	partes = []
	for trozo in _RE_NUMEROS.split((texto or "").strip().casefold()):
		if trozo:
			partes.append((0, int(trozo), "") if trozo.isdigit() else (1, 0, trozo))
	return tuple(partes)


def etiqueta_lista(titulo: str, detalle: str = "") -> str:
	"""Etiqueta de la lista de una vista: «&Lista de notificaciones (no leídas):»."""
	texto = titulo[:1].lower() + titulo[1:] if titulo[:2] != titulo[:2].upper() else titulo
	return _("&Lista de {t}").format(t=texto) + (f" ({detalle})" if detalle else "") + ":"


def url_html(elemento: Any) -> str:
	return (elemento or {}).get("html_url", "") if isinstance(elemento, dict) else ""


def preferencias_lectura(config: Any) -> Callable[[], PreferenciasLectura]:
	"""Lee la lectura por columnas de Preferencias EN CADA ANUNCIO (se aplica sin reiniciar)."""

	def leer() -> PreferenciasLectura:
		return PreferenciasLectura(
			numero_fila=bool(config.obtener("accesibilidad.leer_numero_fila", True)),
			cabecera=bool(config.obtener("accesibilidad.leer_cabecera", True)),
			contenido=bool(config.obtener("accesibilidad.leer_contenido", True)),
		)

	return leer


# ════════════════════════════════════════════════════════════════════════════
# Panel
# ════════════════════════════════════════════════════════════════════════════


class PanelLista(wx.Panel):
	"""Muestra una ``DefinicionVista``.

	:param contexto: ``Contexto`` de la aplicación.
	:param definicion: la vista.
	:param datos: diccionario libre con lo que necesite la vista (``repo``, ``filtro``...).
	:param al_cambiar_acciones: avisa a la ventana para que rehaga su menú «Acciones».
	"""

	def __init__(self, padre: wx.Window, contexto: Any, definicion: DefinicionVista, datos: dict | None = None,
		etiqueta: str | None = None) -> None:
		super().__init__(padre)
		self.ctx = contexto
		self.definicion = definicion
		self.datos: dict = dict(datos or {})
		self.elementos: list[Any] = []
		self.visibles: list[Any] = []
		self.filtro = ""
		self.pagina = 0
		self.hay_mas = False
		self.total: int | None = None
		self.cargando = False
		self.cargado = False
		self._tarea = None
		self._version_carga = 0
		#: Cuándo llegaron los datos por última vez (``time.monotonic``); 0 si nunca.
		self.ultima_carga = 0.0
		# Cuántos elementos había al terminar cada página cargada: la recarga en silencio rehace
		# las primeras y deja tal cual lo que venga detrás del tope (MAXIMO_PAGINAS_EN_SILENCIO).
		self._fin_paginas: list[int] = []
		# (columna, descendente) o None (el orden en que llegan de GitHub). Se recuerda por vista.
		self.orden: tuple[str, bool] | None = self._orden_guardado()

		sizer = wx.BoxSizer(wx.VERTICAL)
		# Etiqueta ANTES que la lista: el lector la toma como nombre de la lista.
		# Letra de acceso común a todas las listas de contenido (Alt+L): no choca con los
		# menús de las ventanas ni con «Secciones».
		self.etiqueta = wx.StaticText(self, label=etiqueta or etiqueta_lista(definicion.titulo))
		sizer.Add(self.etiqueta, 0, wx.LEFT | wx.TOP | wx.RIGHT, 4)
		self.columnas = definicion.columnas_visibles(contexto.config)
		self.lista = ListaAccesible(
			self,
			nombre=definicion.titulo,
			columnas=[(c.titulo, self.FromDIP(c.ancho)) for c in self.columnas],
			leer_preferencias=preferencias_lectura(contexto.config),
		)
		sizer.Add(self.lista, 1, wx.EXPAND | wx.ALL, 4)
		self.estado = wx.StaticText(self, label="")
		sizer.Add(self.estado, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)
		self.SetSizer(sizer)

		self.lista.Bind(wx.EVT_LIST_COL_CLICK, self._al_pulsar_cabecera)
		self.lista.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._al_activar)
		self.lista.Bind(wx.EVT_LIST_ITEM_FOCUSED, self._al_enfocar)
		self.lista.Bind(wx.EVT_KEY_DOWN, self._al_pulsar)
		vincular_menu_contextual(self.lista, self.crear_menu)
		self.lista.SetHelpText(_(
			"{titulo}. Intro abre; Aplicaciones o Mayúsculas+F10 muestra las acciones; F5 actualiza; "
			"Control+F filtra; Control+C copia la fila; Control+Mayúsculas+C copia el enlace; "
			"Control+B abre en el navegador; Control+I muestra todos los detalles. Izquierda y derecha "
			"leen las columnas; Control+J ordena por la columna que se está leyendo y Control+Mayúsculas+J "
			"elige el orden."
		).format(titulo=definicion.titulo))
		# Las columnas elegidas en Preferencias se aplican sin reiniciar. La configuración
		# guarda los métodos con referencia débil: un panel cerrado no recibe avisos.
		suscribir = getattr(contexto.config, "suscribir", None)
		if callable(suscribir):
			suscribir(self._al_cambiar_config, prefijo="listas.")

	def _al_cambiar_config(self, clave: str, _anterior: Any, _nuevo: Any) -> None:
		wx.CallAfter(self._aplicar_config, clave)

	def _aplicar_config(self, clave: str) -> None:
		if not self:
			return
		if clave.startswith("listas.columnas"):
			self.rehacer_columnas()
		elif clave == "listas.fechas_relativas":
			self.refrescar_filas()

	# ── Datos ─────────────────────────────────────────────────────────────────

	@property
	def elemento(self) -> Any:
		"""Elemento enfocado (o ``None``)."""
		fila = self.lista.fila_actual()
		if fila == wx.NOT_FOUND or fila >= len(self.visibles):
			return None
		return self.visibles[fila]

	def fila_de(self, elemento: Any) -> list[str]:
		valores = []
		for columna in self.columnas:
			try:
				valores.append(str(columna.valor(elemento, self.ctx) or ""))
			except Exception:  # noqa: BLE001 - un dato raro de la API no debe romper toda la lista
				log.debug("Columna %s falló con un elemento", columna.id, exc_info=True)
				valores.append("")
		return valores

	def _texto_busqueda(self, elemento: Any) -> str:
		if self.definicion.texto_busqueda:
			return self.definicion.texto_busqueda(elemento)
		return " ".join(self.fila_de(elemento))

	def _aplicar_filtro(self) -> None:
		if self.filtro:
			buscado = self.filtro.casefold()
			self.visibles = [e for e in self.elementos if buscado in self._texto_busqueda(e).casefold()]
		else:
			self.visibles = list(self.elementos)
		self._ordenar_visibles()

	# ── Orden ─────────────────────────────────────────────────────────────────

	def _orden_guardado(self) -> tuple[str, bool] | None:
		guardado = (self.ctx.config.obtener("listas.orden", {}) or {}).get(self.definicion.id) if self.ctx.config else None
		if isinstance(guardado, list) and len(guardado) == 2 and any(c.id == guardado[0] for c in self.definicion.columnas):
			return str(guardado[0]), bool(guardado[1])
		return None

	def _guardar_orden(self) -> None:
		if not self.ctx.config:
			return
		ordenes = dict(self.ctx.config.obtener("listas.orden", {}) or {})
		if self.orden:
			ordenes[self.definicion.id] = [self.orden[0], self.orden[1]]
		else:
			ordenes.pop(self.definicion.id, None)
		try:
			self.ctx.config.establecer("listas.orden", ordenes)
		except Exception:  # noqa: BLE001 - no recordar el orden no impide ordenar
			log.warning("No se pudo guardar el orden de la lista %s", self.definicion.id, exc_info=True)

	def columna_de_orden(self) -> Columna | None:
		if not self.orden:
			return None
		return next((c for c in self.definicion.columnas if c.id == self.orden[0]), None)

	def clave_orden(self, columna: Columna, elemento: Any) -> Any:
		"""Valor por el que se ordena ``elemento`` en ``columna`` (``()`` o ``None`` si no tiene)."""
		if columna.orden is not None:
			try:
				return columna.orden(elemento)
			except Exception:  # noqa: BLE001 - un dato raro va al final, no rompe la lista
				log.debug("Clave de orden de %s falló", columna.id, exc_info=True)
				return None
		from app.services import formato

		with formato.modo_orden():
			return clave_natural(_valor_seguro(columna, elemento, self.ctx))

	def _ordenar_visibles(self) -> None:
		columna = self.columna_de_orden()
		if columna is None:
			return
		claves = [(self.clave_orden(columna, e), e) for e in self.visibles]
		# Los que no tienen valor van siempre al final, en el orden en que llegaron.
		con_valor = [par for par in claves if par[0] not in (None, (), "")]
		sin_valor = [e for clave, e in claves if clave in (None, (), "")]
		try:
			con_valor.sort(key=lambda par: par[0], reverse=self.orden[1])
		except TypeError:
			# Claves de tipos que no se comparan (orden propio mal declarado): se usa el texto.
			con_valor.sort(key=lambda par: clave_natural(str(par[0])), reverse=self.orden[1])
		self.visibles = [e for _clave, e in con_valor] + sin_valor

	def descripcion_orden(self) -> str:
		columna = self.columna_de_orden()
		if columna is None:
			return _("Orden original, el que da GitHub.")
		if self.orden[1]:
			return _("Ordenada por {c}, descendente.").format(c=columna.titulo)
		return _("Ordenada por {c}, ascendente.").format(c=columna.titulo)

	def ordenar_por(self, columna_id: str | None, descendente: bool = False, anunciar: bool = True) -> None:
		"""Ordena lo cargado por una columna (``None``: el orden original) sin perder el elemento enfocado."""
		elemento = self.elemento
		self.orden = (columna_id, descendente) if columna_id else None
		self._guardar_orden()
		self.refrescar_filas()
		if elemento is not None and elemento in self.visibles:
			self.lista.enfocar_fila(self.visibles.index(elemento), anunciar=False)
		if anunciar:
			self.ctx.avisar(self.descripcion_orden())

	def alternar_orden(self, columna: Columna) -> None:
		"""Primera vez ascendente, después descendente y después el orden original."""
		if not self.orden or self.orden[0] != columna.id:
			self.ordenar_por(columna.id, False)
		elif not self.orden[1]:
			self.ordenar_por(columna.id, True)
		else:
			self.ordenar_por(None)

	def ordenar_columna_actual(self) -> None:
		indice = self.lista.columna_actual()
		if self.columnas:
			self.alternar_orden(self.columnas[indice if 0 <= indice < len(self.columnas) else 0])

	def pedir_orden(self) -> None:
		"""Diálogo con todas las columnas en los dos sentidos y el orden original."""
		from app.ui.comunes import elegir_uno

		opciones: list[tuple[str | None, bool]] = [(None, False)]
		textos = [_("Orden original, el que da GitHub")]
		for columna in self.columnas:
			for descendente in (False, True):
				opciones.append((columna.id, descendente))
				plantilla = _("{c}, descendente") if descendente else _("{c}, ascendente")
				textos.append(plantilla.format(c=columna.titulo))
		actual = opciones.index(self.orden) if self.orden in opciones else 0
		eleccion = elegir_uno(self, _("Ordenar la lista"), pgettext("lista", "&Ordenar por:"), textos, actual,
			ayuda=_("Ordena los elementos ya cargados. Si hay más páginas, cárguelas antes con Control+M para "
				"ordenarlo todo. Las fechas, los números y los tamaños se ordenan por su valor."))
		if eleccion is not None:
			columna_id, descendente = opciones[eleccion]
			self.ordenar_por(columna_id, descendente)

	def refrescar_filas(self, conservar_foco: bool = True) -> None:
		"""Vuelve a pintar la lista con los datos actuales (sin pedir nada a la red)."""
		self._aplicar_filtro()
		self.lista.reemplazar_filas([self.fila_de(e) for e in self.visibles], conservar_foco=conservar_foco)
		self._actualizar_estado()

	def rehacer_columnas(self) -> None:
		"""Aplica un cambio de columnas de Preferencias en una lista ya abierta."""
		nuevas = self.definicion.columnas_visibles(self.ctx.config)
		if [c.id for c in nuevas] == [c.id for c in self.columnas]:
			return
		self.columnas = nuevas
		self.lista.limpiar()
		self.lista.DeleteAllColumns()
		for indice, columna in enumerate(self.columnas):
			self.lista.InsertColumn(indice, columna.titulo, width=self.FromDIP(columna.ancho))
		self.lista.reiniciar_columna()
		self.refrescar_filas()

	def _actualizar_estado(self) -> None:
		partes = []
		if self.cargando:
			partes.append(_("Cargando…"))
		cantidad = len(self.visibles)
		if self.filtro:
			partes.append(_("{n} de {t} elementos con el filtro «{f}»").format(n=cantidad, t=len(self.elementos), f=self.filtro))
		else:
			partes.append(_("{n} elementos").format(n=cantidad))
		columna = self.columna_de_orden()
		if columna is not None:
			plantilla = _("ordenada por {c}, descendente") if self.orden[1] else _("ordenada por {c}, ascendente")
			partes.append(plantilla.format(c=columna.titulo))
		if self.total is not None and self.total > len(self.elementos):
			partes.append(_("de {t} en total").format(t=self.total))
		if self.hay_mas:
			partes.append(_("hay más: se cargan al llegar al final o con Control+M"))
		self.estado.SetLabel(", ".join(partes) + ".")

	# ── Carga ─────────────────────────────────────────────────────────────────

	def cargar(self, reiniciar: bool = True, anunciar: bool = True, silenciosa: bool = False) -> None:
		"""Pide los datos en segundo plano. Con ``reiniciar`` empieza por la primera página.

		:param silenciosa: actualización que no ha pedido la persona: no suena ni avisa si falla,
			no repinta si nada cambió y conserva el elemento enfocado (ver ``actualizar_en_silencio``).
		"""
		if self.cargando and not reiniciar:
			return
		# En silencio se vuelven a pedir las páginas que la persona ya tenía (incidencia #16), y
		# ``pagina`` no se toca hasta que lleguen: si la recarga falla, Control+M sigue por donde iba.
		paginas = min(max(1, self.pagina), MAXIMO_PAGINAS_EN_SILENCIO) if silenciosa else 1
		if reiniciar:
			if not silenciosa:
				self.pagina = 0
			self._version_carga += 1
		version = self._version_carga
		siguiente = 1 if silenciosa else self.pagina + 1
		if self.definicion.requiere_sesion and getattr(self.ctx, "cuenta", True) is None:
			# Sin sesión no se pide nada a GitHub: se explica qué hacer.
			self.elementos, self.visibles, self.cargado, self.hay_mas = [], [], True, False
			self.lista.limpiar()
			self.estado.SetLabel(_("Necesita iniciar sesión para ver esta sección. Use Archivo, Iniciar sesión (Control+Mayúsculas+L)."))
			return
		self.cargando = True
		self._actualizar_estado()
		api = self.ctx.api()
		columnas_visibles = {c.id for c in self.columnas}

		def trabajo(tarea):
			if paginas > 1:
				resultado, fines = self._pedir_paginas(api, paginas)
			else:
				resultado, fines = self.definicion.cargar(api, siguiente, self), None
			if self.definicion.completar is not None:
				elementos = getattr(resultado, "elementos", resultado)
				try:
					self.definicion.completar(api, list(elementos or []), columnas_visibles)
				except Exception:  # noqa: BLE001 - sin los datos extra, la lista se ve igual (columnas vacías)
					log.warning("No se pudieron completar los elementos de %s", self.definicion.id, exc_info=True)
			return resultado, fines

		def al_terminar(respuesta):
			if not self or version != self._version_carga:
				return  # una recarga posterior ya sustituyó a esta
			resultado, fines = respuesta
			if silenciosa:
				self._recibir_en_silencio(resultado, fines)
			else:
				self._recibir(resultado, siguiente, reiniciar, anunciar)

		def al_fallar(error):
			if not self or version != self._version_carga:
				return
			self.cargando = False
			self._actualizar_estado()
			mensaje = getattr(error, "mensaje_usuario", None) or str(error)
			if silenciosa:
				# Nadie lo ha pedido: no se interrumpe con un error. Se reintentará en la próxima vuelta.
				log.info("La actualización automática de %s ha fallado: %s", self.definicion.id, mensaje)
				return
			self.estado.SetLabel(_("No se pudo cargar: {m}").format(m=mensaje))
			self.ctx.sonar("error")
			self.ctx.avisar(_("Error al cargar {t}: {m}").format(t=self.definicion.titulo, m=mensaje))

		self._tarea = self.ctx.tareas.enviar(
			trabajo, al_terminar=al_terminar, al_fallar=al_fallar,
			nombre=f"vista:{self.definicion.id}", duplicadas="permitir",
		)

	def _recibir(self, resultado: Any, numero: int, reiniciar: bool, anunciar: bool) -> None:
		from app.services.github.cliente import Pagina

		if isinstance(resultado, Pagina):
			nuevos = list(resultado.elementos)
			self.hay_mas = self.definicion.paginada and resultado.hay_mas
			if resultado.total is not None:
				self.total = resultado.total
		else:
			nuevos = list(resultado or [])
			self.hay_mas = False
		self.pagina = numero
		self.cargando = False
		self.cargado = True
		self.ultima_carga = time.monotonic()
		if reiniciar:
			self.elementos = nuevos
			self._fin_paginas = [len(nuevos)]
			self._aplicar_filtro()
			self.lista.reemplazar_filas([self.fila_de(e) for e in self.visibles], conservar_foco=True)
			self.lista.reiniciar_columna()
		else:
			self.elementos.extend(nuevos)
			self._fin_paginas.append(len(self.elementos))
			anteriores = len(self.visibles)
			enfocado = self.elemento
			self._aplicar_filtro()
			if self.columna_de_orden() is not None:
				# Con la lista ordenada lo nuevo se reparte entre lo que ya había: se repinta entera.
				self.lista.reemplazar_filas([self.fila_de(e) for e in self.visibles], conservar_foco=True)
				if enfocado is not None and enfocado in self.visibles:
					self.lista.enfocar_fila(self.visibles.index(enfocado), anunciar=False)
			else:
				for elemento in self.visibles[anteriores:]:
					self.lista.agregar_fila(self.fila_de(elemento))
		self._actualizar_estado()
		self._avisar_cambio()
		if self.lista.numero_filas() and self.lista.fila_actual() == wx.NOT_FOUND:
			self.lista.enfocar_fila(0, anunciar=False)
		if not anunciar:
			return
		if not self.elementos:
			self.ctx.sonar("vacio")
			if self.lista.HasFocus() or self.ctx.config.obtener("accesibilidad.anunciar_total", True):
				self.ctx.avisar(self.definicion.texto_vacio or _("No hay elementos."), interrumpir=False)
			return
		if reiniciar:
			if self.definicion.sonido_carga:
				self.ctx.sonar("listo")
			if self.ctx.config.obtener("accesibilidad.anunciar_total", True) and self.lista.HasFocus():
				self.ctx.avisar(self.estado.GetLabel(), interrumpir=False)
		else:
			self.ctx.sonar("pagina")
			self.ctx.avisar(_("{n} elementos más cargados.").format(n=len(nuevos)), interrumpir=False)

	def identidad(self, elemento: Any) -> Any:
		"""Lo que identifica a un elemento entre dos cargas (para no perderlo ni contarlo como nuevo)."""
		if isinstance(elemento, dict):
			for clave in ("node_id", "id", "full_name", "html_url", "url", "login", "name"):
				valor = elemento.get(clave)
				if valor:
					return clave, valor
		for atributo in ("id", "ruta", "nombre"):
			valor = getattr(elemento, atributo, None)
			if isinstance(valor, (str, int)) and valor:
				return atributo, valor
		return tuple(self.fila_de(elemento))

	def actualizar_en_silencio(self) -> bool:
		"""Vuelve a pedir lo cargado sin molestar. Devuelve si se ha pedido.

		Se piden otra vez todas las páginas que la persona ya tenía (hasta
		``MAXIMO_PAGINAS_EN_SILENCIO``; lo de detrás se queda como estaba), así no pierde lo que
		estaba leyendo. Antes solo se recargaba la primera y, con más de una página cargada, no se
		hacía nada: las listas largas, como las estrellas o los vigilados, no se ponían nunca al día
		(incidencia #16). No se hace si está cargando o si aún no se cargó nunca (eso lo hace
		mostrar la sección).
		"""
		if self.cargando or not self.cargado:
			return False
		if self.definicion.requiere_sesion and getattr(self.ctx, "cuenta", True) is None:
			return False
		self.cargar(reiniciar=True, anunciar=False, silenciosa=True)
		return True

	def _pedir_paginas(self, api: Any, paginas: int) -> tuple[Any, list[int]]:
		"""Pide seguidas las páginas 1 a ``paginas`` (en el hilo de trabajo) y las junta.

		Devuelve la página combinada y cuántos elementos había al terminar cada una. Se para
		antes si GitHub dice que ya no hay más (alguien quitó elementos).
		"""
		from app.services.github.cliente import Pagina

		elementos: list = []
		fines: list[int] = []
		ultima: Any = None
		for numero in range(1, paginas + 1):
			ultima = self.definicion.cargar(api, numero, self)
			if not isinstance(ultima, Pagina):
				return ultima, [len(ultima or [])]  # no es por páginas: lo que da es todo
			elementos.extend(ultima.elementos)
			fines.append(len(elementos))
			if not ultima.hay_mas:
				break
		return Pagina(elementos, siguiente=ultima.siguiente, ultima=ultima.ultima, total=ultima.total,
			numero=ultima.numero, incompleto=ultima.incompleto), fines

	def _recibir_en_silencio(self, resultado: Any, fines: list[int] | None = None) -> None:
		from app.services.github.cliente import Pagina

		if isinstance(resultado, Pagina):
			nuevos = list(resultado.elementos)
			hay_mas = self.definicion.paginada and resultado.hay_mas
			if resultado.total is not None:
				self.total = resultado.total
		else:
			nuevos = list(resultado or [])
			hay_mas = False
		fines = list(fines or [len(nuevos)])
		# Si había más páginas que las que se vuelven a pedir, lo de detrás se conserva tal cual
		# (sin repetir lo que ahora haya subido a las primeras) y se sigue en la misma página.
		if hay_mas and len(self._fin_paginas) > len(fines):
			vistos = {self.identidad(e) for e in nuevos}
			for inicio, fin in zip(self._fin_paginas[len(fines) - 1:], self._fin_paginas[len(fines):], strict=False):
				nuevos.extend(e for e in self.elementos[inicio:fin] if self.identidad(e) not in vistos)
				fines.append(len(nuevos))
			hay_mas = self.hay_mas
		self.hay_mas = hay_mas
		self.pagina = len(fines)
		self._fin_paginas = fines
		self.cargando = False
		self.ultima_carga = time.monotonic()
		antes = {self.identidad(e) for e in self.elementos}
		filas_antes = [self.fila_de(e) for e in self.visibles]
		enfocado = self.elemento
		identidad_enfocado = self.identidad(enfocado) if enfocado is not None else None
		self.elementos = nuevos
		self._aplicar_filtro()
		filas = [self.fila_de(e) for e in self.visibles]
		if filas != filas_antes:
			self.lista.reemplazar_filas(filas, conservar_foco=True)
			# Se sigue en el mismo elemento aunque hayan llegado otros encima (Inicio, por ejemplo).
			if identidad_enfocado is not None:
				posicion = next((i for i, e in enumerate(self.visibles) if self.identidad(e) == identidad_enfocado), None)
				if posicion is not None and posicion != self.lista.fila_actual():
					self.lista.enfocar_fila(posicion, anunciar=False)
		self._actualizar_estado()
		self._avisar_cambio()
		llegados = sum(1 for e in nuevos if self.identidad(e) not in antes)
		if llegados and antes and self.ctx.config.obtener("listas.anunciar_nuevos", True):
			self.ctx.sonar("pagina")
			self.ctx.avisar(ngettext("{n} elemento nuevo en {t}.", "{n} elementos nuevos en {t}.", llegados).format(
				n=llegados, t=self.definicion.titulo), interrumpir=False)

	def cargar_mas(self) -> None:
		if self.hay_mas and not self.cargando:
			self.cargar(reiniciar=False)
		elif not self.hay_mas:
			self.ctx.avisar(_("No hay más elementos."))

	def cargar_si_hace_falta(self) -> None:
		if not self.cargado and not self.cargando:
			self.cargar()

	def quitar(self, elemento: Any) -> None:
		"""Quita un elemento de la lista (tras borrarlo) sin recargar."""
		if elemento in self.elementos:
			posicion = self.elementos.index(elemento)
			self.elementos.pop(posicion)
			self._fin_paginas = [fin - 1 if fin > posicion else fin for fin in self._fin_paginas]
		if elemento in self.visibles:
			fila = self.visibles.index(elemento)
			self.visibles.pop(fila)
			self.lista.eliminar_fila(fila)
		self._actualizar_estado()
		self._avisar_cambio()

	def sustituir(self, antiguo: Any, nuevo: Any) -> None:
		"""Pone ``nuevo`` en lugar de ``antiguo`` (tras editarlo) sin mover el foco."""
		if antiguo in self.elementos:
			self.elementos[self.elementos.index(antiguo)] = nuevo
		if antiguo in self.visibles:
			fila = self.visibles.index(antiguo)
			self.visibles[fila] = nuevo
			self.lista.actualizar_fila(fila, self.fila_de(nuevo))
		self._avisar_cambio()

	def _avisar_cambio(self) -> None:
		if self.definicion.al_cambiar is None:
			return
		try:
			self.definicion.al_cambiar(self)
		except Exception:  # noqa: BLE001 - un aviso fallido no debe romper la lista
			log.warning("Falló el aviso de cambio de la vista %s", self.definicion.id, exc_info=True)

	# ── Acciones ──────────────────────────────────────────────────────────────

	def acciones_comunes(self) -> list[Accion]:
		comunes = [
			Accion(_("&Actualizar"), lambda p, e: p.cargar(), "F5", requiere_elemento=False, separador_antes=True),
			Accion(_("Cargar &más"), lambda p, e: p.cargar_mas(), "Ctrl+M", requiere_elemento=False,
				disponible=lambda p, e: p.hay_mas),
			Accion(_("&Filtrar la lista…"), lambda p, e: p.pedir_filtro(), "Ctrl+F", requiere_elemento=False),
			Accion(_("&Quitar el filtro"), lambda p, e: p.quitar_filtro(), "Ctrl+Shift+F", requiere_elemento=False,
				disponible=lambda p, e: bool(p.filtro)),
			Accion(_("C&opiar la fila"), lambda p, e: p.copiar_fila(), "Ctrl+C"),
			# Una sola entrada en el menú: la «y» es la única letra libre en todas las listas.
			# Control+J (la columna que se está leyendo) se atiende en _al_pulsar.
			Accion(_("Ordenar por columna &y sentido…"), lambda p, e: p.pedir_orden(), "Ctrl+Shift+J", requiere_elemento=False),
		]
		if self.definicion.url:
			comunes += [
				Accion(_("Copiar el &enlace"), lambda p, e: p.copiar_enlace(), "Ctrl+Shift+C"),
				Accion(_("Abrir en el &navegador"), lambda p, e: p.abrir_navegador(), "Ctrl+B"),
			]
		comunes.append(Accion(_("&Detalles completos…"), lambda p, e: p.mostrar_detalles(), "Ctrl+I"))
		return comunes

	def todas_las_acciones(self) -> list[Accion]:
		return list(self.definicion.acciones) + self.acciones_comunes()

	def acciones_disponibles(self) -> list[Accion]:
		elemento = self.elemento
		resultado = []
		for accion in self.todas_las_acciones():
			if accion.requiere_elemento and elemento is None:
				continue
			if accion.disponible is not None:
				try:
					if not accion.disponible(self, elemento):
						continue
				except Exception:  # noqa: BLE001 - una condición rota oculta la acción, no la ventana
					log.debug("Condición de acción falló", exc_info=True)
					continue
			resultado.append(accion)
		return resultado

	def ejecutar(self, accion: Accion) -> None:
		elemento = self.elemento
		if accion.requiere_elemento and elemento is None:
			self.ctx.avisar(_("No hay ningún elemento elegido."))
			return
		try:
			accion.funcion(self, elemento)
		except Exception as error:  # noqa: BLE001 - se informa y se registra, la ventana sigue viva
			log.exception("Fallo en la acción %s", accion.etiqueta)
			from app.ui.accesibilidad.dialogos import mostrar_error

			mostrar_error(self, getattr(error, "mensaje_usuario", None) or str(error), _("Error"))

	def crear_menu(self, acciones: list[Accion] | None = None, en_barra: bool = False) -> wx.Menu:
		"""Menú con las acciones disponibles (contextual y menú «Acciones» de la ventana).

		:param en_barra: en la barra de menús el atajo se escribe entre paréntesis y NO
			con tabulador: con tabulador, wx lo registraría como atajo de toda la ventana
			y Ctrl+C dejaría de copiar en los cuadros de texto. Las teclas las atiende
			la propia lista.
		"""
		menu = wx.Menu()
		primero = True
		for accion in acciones if acciones is not None else self.acciones_disponibles():
			if accion.separador_antes and not primero:
				menu.AppendSeparator()
			if accion.atajo:
				atajo = atajo_visible(accion.atajo)
				etiqueta = accion.etiqueta + (f" ({atajo})" if en_barra else f"\t{atajo}")
			else:
				etiqueta = accion.etiqueta
			item = menu.Append(wx.ID_ANY, etiqueta, accion.ayuda)
			menu.Bind(wx.EVT_MENU, lambda _evento, a=accion: wx.CallAfter(self.ejecutar, a), item)
			primero = False
		return menu

	def atajo_de(self, evento: wx.KeyEvent) -> Accion | None:
		"""Acción cuyo atajo coincide con la tecla pulsada (las atajos se escriben como en los menús)."""
		texto = texto_tecla(evento)
		if not texto:
			return None
		for accion in self.acciones_disponibles():
			if accion.atajo and normalizar_atajo(accion.atajo) == texto:
				return accion
		return None

	def atender_desde_secciones(self, evento: wx.KeyEvent) -> bool:
		"""Atajo de esta lista pulsado en la lista de secciones (incidencia #6). ``True`` si se atendió.

		Se ejecutan las órdenes que no necesitan un elemento elegido (marcar todas como leídas,
		nueva issue, actualizar, filtrar, ordenar...). Las que actúan sobre un elemento no: desde
		las secciones no se ve cuál es y Suprimir podría borrar algo a ciegas; se explica cómo hacerlo.
		"""
		texto = texto_tecla(evento)
		if not texto:
			return False
		for accion in self.acciones_disponibles():
			if not accion.atajo or normalizar_atajo(accion.atajo) != texto:
				continue
			if accion.requiere_elemento:
				self.ctx.avisar(_("«{a}» actúa sobre un elemento: entre en la lista con Tabulador o Intro y elíjalo.").format(
					a=accion.etiqueta.replace("&", "")))
			else:
				self.ejecutar(accion)
			return True
		return False

	# ── Acciones comunes ──────────────────────────────────────────────────────

	def pedir_filtro(self) -> None:
		from app.ui.accesibilidad.dialogos import pedir_texto

		texto = pedir_texto(self, _("&Texto que deben contener los elementos:"), _("Filtrar la lista"), self.filtro)
		if texto is None:
			return
		self.filtro = texto.strip()
		self.refrescar_filas(conservar_foco=False)
		if self.lista.numero_filas():
			self.lista.enfocar_fila(0, anunciar=False)
		self.lista.SetFocus()
		self.ctx.avisar(self.estado.GetLabel())

	def quitar_filtro(self) -> None:
		self.filtro = ""
		self.refrescar_filas()
		self.ctx.avisar(_("Filtro quitado. ") + self.estado.GetLabel())

	def copiar_fila(self) -> None:
		elemento = self.elemento
		if elemento is None:
			return
		textos = [f"{c.titulo}: {v}" for c, v in zip(self.columnas, self.fila_de(elemento), strict=False) if v]
		if copiar_texto("\n".join(textos)):
			self.ctx.sonar("copiado")
			self.ctx.avisar(_("Copiado."))

	def copiar_enlace(self) -> None:
		url = self.definicion.url(self.elemento) if self.definicion.url and self.elemento is not None else ""
		if url and copiar_texto(url):
			self.ctx.sonar("copiado")
			self.ctx.avisar(_("Enlace copiado."))
		else:
			self.ctx.avisar(_("Este elemento no tiene enlace."))

	def abrir_navegador(self) -> None:
		url = self.definicion.url(self.elemento) if self.definicion.url and self.elemento is not None else ""
		if url:
			webbrowser.open(url)
		else:
			self.ctx.avisar(_("Este elemento no tiene enlace."))

	def mostrar_detalles(self) -> None:
		elemento = self.elemento
		if elemento is None:
			return
		if self.definicion.detalle:
			texto = self.definicion.detalle(elemento, self.ctx)
		else:
			texto = "\n".join(f"{c.titulo}: {v}" for c in self.definicion.columnas if (v := _valor_seguro(c, elemento, self.ctx)))
		from app.ui.dialogo_texto import DialogoTexto

		dialogo = DialogoTexto(self, _("Detalles"), _("&Detalles:"), texto, copiable=True)
		dialogo.ShowModal()
		dialogo.Destroy()

	# ── Eventos ───────────────────────────────────────────────────────────────

	def _al_pulsar_cabecera(self, evento: wx.ListEvent) -> None:
		indice = evento.GetColumn()
		if 0 <= indice < len(self.columnas):
			self.alternar_orden(self.columnas[indice])

	def _al_activar(self, evento: wx.ListEvent) -> None:
		elemento = self.elemento
		if elemento is not None and self.definicion.activar:
			try:
				self.definicion.activar(self, elemento)
			except Exception as error:  # noqa: BLE001
				log.exception("Fallo al abrir un elemento de %s", self.definicion.id)
				from app.ui.accesibilidad.dialogos import mostrar_error

				mostrar_error(self, getattr(error, "mensaje_usuario", None) or str(error), _("Error"))

	def _al_enfocar(self, evento: wx.ListEvent) -> None:
		evento.Skip()
		# Al llegar a la última fila se pide la página siguiente, sin mover el foco.
		if self.hay_mas and not self.cargando and not self.filtro and evento.GetIndex() >= len(self.visibles) - 1:
			self.cargar(reiniciar=False)

	def _al_pulsar(self, evento: wx.KeyEvent) -> None:
		if texto_tecla(evento) == "Ctrl+J":
			self.ordenar_columna_actual()
			return
		accion = self.atajo_de(evento)
		if accion is not None:
			self.ejecutar(accion)
			return
		evento.Skip()


def _valor_seguro(columna: Columna, elemento: Any, ctx: Any) -> str:
	try:
		return str(columna.valor(elemento, ctx) or "")
	except Exception:  # noqa: BLE001
		return ""


# ── Teclas ───────────────────────────────────────────────────────────────────

_NOMBRES_TECLA = {
	wx.WXK_F1: "F1", wx.WXK_F2: "F2", wx.WXK_F3: "F3", wx.WXK_F4: "F4", wx.WXK_F5: "F5", wx.WXK_F6: "F6",
	wx.WXK_F7: "F7", wx.WXK_F8: "F8", wx.WXK_F9: "F9", wx.WXK_F11: "F11", wx.WXK_F12: "F12",
	wx.WXK_DELETE: "Supr", wx.WXK_INSERT: "Insert", wx.WXK_BACK: "Retroceso", wx.WXK_RETURN: "Intro",
	wx.WXK_SPACE: "Espacio", wx.WXK_HOME: "Inicio", wx.WXK_END: "Fin",
}


def texto_tecla(evento: wx.KeyEvent) -> str:
	"""«Ctrl+Shift+C», «Supr», «F2»... en el mismo formato que los atajos de las acciones."""
	codigo = evento.GetKeyCode()
	nombre = _NOMBRES_TECLA.get(codigo)
	if nombre is None:
		if 32 < codigo < 127:
			nombre = chr(codigo).upper()
		else:
			return ""
	partes = []
	if evento.ControlDown():
		partes.append("Ctrl")
	if evento.AltDown():
		partes.append("Alt")
	if evento.ShiftDown():
		partes.append("Shift")
	partes.append(nombre)
	return "+".join(partes)


def atajo_visible(atajo: str) -> str:
	"""El atajo en el idioma de la interfaz para enseñarlo («Supr» → «Del» en inglés).

	Los atajos de las acciones se escriben en español («Supr», «Intro») porque así
	se comparan con las pulsaciones (``texto_tecla``); solo se traducen al mostrarlos.
	"""
	nombres = {
		"Supr": pgettext("tecla", "Supr"), "Intro": pgettext("tecla", "Intro"),
		"Retroceso": pgettext("tecla", "Retroceso"), "Espacio": pgettext("tecla", "Espacio"),
		"Inicio": pgettext("tecla", "Inicio"), "Fin": pgettext("tecla", "Fin"), "Mayús": pgettext("tecla", "Mayús"),
	}
	return "+".join(nombres.get(parte, parte) for parte in (atajo or "").split("+")) if atajo else ""


def normalizar_atajo(atajo: str) -> str:
	partes = [p.strip() for p in atajo.replace("Mayús", "Shift").replace("Del", "Supr").split("+")]
	modificadores = [p for p in ("Ctrl", "Alt", "Shift") if p in partes]
	resto = [p.upper() if len(p) == 1 else p for p in partes if p not in ("Ctrl", "Alt", "Shift")]
	return "+".join(modificadores + resto)
