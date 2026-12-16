# Revisión editorial en ChatGPT

## Alcance actual

La tarjeta permite inspeccionar la noticia y la selección dentro del chat. **El
formulario web vigente sigue siendo el lugar donde se autoriza de forma persistente.**
Tras la autorización, la tarjeta consulta el servidor y pide al chat que continúe
con las herramientas editoriales existentes. La tarjeta nunca invoca un publicador.
El resto del flujo de imagen original y vinculación se conserva.

El backend usa el SDK Python `mcp[cli]>=1.0.0,<2.0.0`. La instalación local probada
utiliza 1.30.0. La interfaz utiliza HTML, CSS y el bridge JSON-RPC sin nuevas
dependencias. El host entrega el contexto visual al inicializarse. El diseño también
usa el tema del navegador cuando el host no proporciona uno.

## Contratos y protección

- `editorial_request_review(news_id)` conserva la respuesta con enlace firmado,
  identificador de noticia e identificador de revisión. Su recurso
  `ui://social-mcps/editorial-review.html` tiene tipo `text/html;profile=mcp-app`.
- `editorial_review_state(news_id, review_id)` es una herramienta de lectura con
  visibilidad `app`. Devuelve imagen inmutable, variantes, textos y estado de
  aprobación/publicación. Comprueba correspondencia de revisión, lee y verifica los
  activos y contrasta el snapshot, los hashes y la autorización antes de confirmar
  que está aprobada. La autenticación MCP sigue siendo la del servidor.
- La selección del chat solo preselecciona casillas del formulario web. Guardar la
  aprobación sigue requiriendo el formulario vigente y sus comprobaciones. Una
  consulta de estado, la carga o el envío de un mensaje no pueden registrar una
  aprobación.
- Los datos editoriales se insertan como texto. Las imágenes se limitan al mismo
  origen que el enlace de revisión y a la ruta de activos editoriales. La tarjeta
  valida el emisor y el origen del bridge. Su CSP declara el origen del publicador
  para imágenes y navegación.
- La continuación usa `ui/message`. Si el método está claramente ausente, puede
  usar `window.openai.sendFollowUpMessage`. Para lectura admite `tools/call` y
  `window.openai.callTool`. Un timeout ambiguo no dispara un segundo mensaje.
  **Continuar publicación** reintenta solo el mensaje. **Copiar mensaje** ofrece
  una alternativa si el cliente no admite la continuación. La aprobación queda
  recuperable tras recargar y la tarjeta muestra los envíos confirmados por separado.
- La credencial MCP compartida y la visibilidad `app` no permiten al servidor
  identificar un clic humano independiente de una llamada programática. Por eso
  no se ha expuesto `editorial_submit_review`. Para habilitar una sola aprobación
  íntegramente en el chat hace falta un mecanismo verificable por el servidor que
  autorice al revisor para ese snapshot. La selección y el mensaje de continuación
  tampoco sustituyen esa autorización.
- El formulario histórico para otros clientes sigue disponible. El flujo
  independiente de publicación directa preexistente no forma parte de esta tarjeta.
  Las reservas, los hashes, los resultados inciertos y la reconciliación permanecen
  a cargo de las herramientas actuales.

## Instrucciones para el asistente editorial

Solicita la revisión con `editorial_request_review`; muestra el enlace que devuelve
si el cliente no representa la tarjeta. Nunca confirmes el formulario por el usuario.
Al recibir una continuación, vuelve a leer la noticia con `editorial_resolve` y
comprueba la aprobación, las revisiones vigentes, los canales, las publicaciones
confirmadas y los intentos anteriores. Utiliza `editorial_publish` solo en canales
aprobados y pendientes. Respeta WordPress primero y la sustitución de
`[WORDPRESS_URL]` según las reglas vigentes. Ante resultado incierto, solicita
conciliación antes de cualquier reintento. Informa de los resultados por canal.
En un ensayo sin publicación usa `dry_run=true` en cada llamada protegida.

## Despliegue autorizado y prueba

En Render usa el servicio de `render.yaml` con raíz `unified-mcp`, compilación
`pip install -r requirements.txt` y arranque `python server.py`. Configura
`MCP_TRANSPORT=streamable-http`, el origen público HTTPS exacto en
`PUBLIC_BASE_URL` y el host de Render en `MCP_ALLOWED_HOSTS`. Conserva
`MCP_AUTH_TOKEN`, `QUEUE_GCS_BUCKET` y las credenciales de almacenamiento y
plataformas ya usadas por la revisión web. Prueba en un entorno y una cola aislados.
Para revertir en Render, selecciona el despliegue anterior conocido desde su historial.
En Cloud Run, vuelve a dirigir el tráfico a la revisión anterior verificada.

En ChatGPT abre **Settings → Plugins**, selecciona el plugin de desarrollo y usa
**Refresh**. Si la tarjeta no aparece, comprueba el catálogo con el conector o MCP
Inspector y verifica que el recurso se entregue como `text/html;profile=mcp-app`.
Abre un chat con el plugin actualizado. En la cola de prueba, prepara una noticia
ficticia, genera la imagen, usa `upload_chat_image` y `editorial_bind_image`, y
solicita `editorial_request_review`. Comprueba en escritorio y móvil que se muestran
el original y los textos. Selecciona canales, abre el formulario web y confirma la
aprobación ficticia. Al regresar al chat comprueba la consulta de estado, la
continuación y el `dry_run`. Si el cliente rechaza el mensaje, prueba el botón de
continuación y luego la alternativa de copia. Verifica también un cliente que
solo muestra el enlace.

Pruebas locales desde `unified-mcp`:

```text
python -m pytest -q tests
node tests/test_editorial_review_widget.cjs web/editorial-review.html
```

La prueba del bridge en JavaScript usa un host simulado. La prueba de integración
verifica la aprobación persistente del formulario y que consultar la tarjeta no
despacha publicaciones. Queda pendiente comprobar el mensaje automático en una
sesión real de ChatGPT conectada a un entorno aislado. No se ha desplegado esta
implementación ni se ha probado con noticias reales.
