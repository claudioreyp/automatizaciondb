# Piloto fiscal de ESCALARAI S.A.C.

El piloto cubre boletas y facturas al contado en PEN para el RUC 20615906523, en RMT. La empresa y sucursal se seleccionan en el servidor. Desde el pedido pagado, el personal autorizado revisa el tipo de comprobante, los datos del comprador, los impuestos y el total antes de confirmar.

Al completar el RUC del comprador, el POS busca la razón social en el padrón SUNAT instalado. Si falta el padrón o el RUC no figura, la API del piloto consulta APISUNAT y devuelve el nombre disponible. La consulta funciona también con la emisión pausada. Ante una coincidencia ambigua o si el proveedor no responde, el cajero puede ingresar la razón social verificada del comprador. [Consulta en el widget del proveedor](https://github.com/APISUNAT/apisunat-widget/blob/091682920e2a14b62bd7fa951cb56582e13a671c/src/lib/api/documents.api.ts#L41-L55)

## Primer acceso al POS del piloto

En **Configuración → SUNAT → Vincular con APISUNAT**, el dueño entra con su cuenta del restaurante o con su dispositivo y PIN. El POS identifica la sucursal y las dos series de la ficha del piloto. Al guardar, contrasta el RUC y el `personaId` con el alta del emisor y consulta ambos correlativos en APISUNAT. La consulta conserva los números ya reservados.

El servidor guarda el token verificado cifrado en PostgreSQL. La clave independiente `FISCAL_PILOT_LINK_KEY` reside en Render y debe conservarse entre despliegues. Antes del primer guardado se usa la credencial de alta del servidor. Si cambia la clave de cifrado, el dueño debe verificar y guardar el token de nuevo. La vinculación y el interruptor de emisión se administran por separado.

Para que el primer titular elija su PIN en el POS, el encargado autorizado abre la consola privada interactiva de la API del piloto. Con la emisión pausada, ejecuta `python -m scripts.bootstrap_pilot_owner --enlace-pos` y entrega el enlace directamente al titular por un canal privado. El enlace dura diez minutos. El titular abre el enlace en el navegador que usará para el POS, introduce sus nombres, apellidos y PIN de cuatro dígitos, y continúa a **Activar acceso por PIN** para vincular su dispositivo. Después entra con el PIN que eligió. El comando requiere que el piloto esté disponible para un primer acceso. Si ya tiene titular, dispositivo activo o invitación pendiente, el encargado revisa el acceso existente.

Si el titular ya tiene una cuenta de correo en el POS, el encargado autorizado puede abrir la consola privada del servicio y ejecutar `python -m scripts.bootstrap_pilot_owner --correo-existente` con la emisión pausada. Debe introducir el correo de esa cuenta y entregar el enlace privado al titular. En el dominio del piloto, el titular inicia sesión con su contraseña habitual y acepta el acceso a la sucursal. El enlace dura diez minutos y admite una aceptación. La API asocia la identidad autenticada a la sucursal del piloto. Este flujo requiere tener configurado Supabase Auth para el mismo proveedor en la web y la API del piloto.

Si el enlace caducó, el encargado puede generar otro para el mismo correo. Si ya existe un dueño o una invitación de dueño para otro correo, la consola solicita revisar el alta existente.

Después de migrar la base dedicada y configurar el dominio HTTPS del piloto en `POS_PUBLIC_BASE_URL`, abre la consola privada interactiva de su servicio API. Con la emisión pausada, ejecuta `python -m scripts.bootstrap_pilot_owner`. El dueño introduce sus nombres, apellidos y un PIN de cuatro dígitos. La terminal oculta el PIN durante las dos entradas.

Abre el enlace que aparece en esa consola en el navegador donde el dueño usará el POS. El enlace vence en diez minutos y permite activar un dispositivo. Después, el dueño ingresa con su PIN y administra los accesos desde el POS. Si el primer enlace se pierde o vence antes de usarse, vuelve a ejecutar el comando con el mismo nombre y PIN. El enlace anterior caduca al crear el nuevo. Tras la primera activación se usan los controles habituales de dispositivos.

## Alta del emisor

### Instalación aislada

El proyecto web del piloto es `escalar-fiscal-piloto` en Vercel. En la rama `codex/piloto-fiscal-aislado`, el archivo de Blueprint de Render para esta instalación es **render.piloto.yaml**. Su vista previa debe mostrar exactamente dos recursos nuevos, `escalar-fiscal-piloto-api` y `escalar-fiscal-piloto-db`. Elegir el proyecto independiente y comprobar los nombres y el presupuesto antes de aplicar.

Render proporciona a la API la conexión interna a su propia base. El comando de despliegue comprueba el nombre y usuario de PostgreSQL antes de migrar. Sobre una base vacía crea solo el negocio Escalar y la sucursal del piloto. En despliegues posteriores verifica ambos y conserva sus datos. La instalación nace con emisión pausada, sin credenciales de APISUNAT, ni series, pedidos o pagos de ejemplo.

En el despliegue completo, el navegador usa `/api/v1` en el dominio del piloto. El proxy debe apuntar al servicio independiente. Comprobar una sesión de dispositivo después de recargar y revisar desde el pedido que la vista previa muestra el envío y coincide con el total cobrado. Hasta que se complete el alta, la página pública de preparación solo muestra una simulación.

### Vinculación fiscal

1. Cotejar el RUC, razón social, domicilio, ubigeo y régimen en la ficha RUC y la empresa **de producción** de APISUNAT. El titular debe haber completado el alta en el portal y tener desactivado Nuevo RUS para este piloto. APISUNAT documenta la carga del certificado, el usuario secundario y las credenciales de GRE en su portal. La API pública documenta el envío de comprobantes y la consulta de numeración. [Guía del proveedor](https://docs.apisunat.com/otras-guias/pase-a-produccion) · [API de emisión](https://docs.apisunat.com/api-rest/personas)
2. Confirmar el negocio y la sucursal en la instalación productiva. Reservar una serie exclusiva por tipo y cotejar el último correlativo de cada una con los registros del emisor. Registrar las referencias de la verificación. Usar cero solo para una serie confirmada como nueva.
3. Generar una credencial de reemplazo de producción en la empresa correcta y guardarla en los secretos del servidor. Identificar sus otros consumidores antes de retirar la credencial anterior. Las credenciales del proveedor, del certificado y de SOL nunca se introducen en el POS.
4. En Render configurar `FISCAL_PILOT_ENABLED=true`, `FISCAL_PILOT_ISSUANCE_ENABLED=false`, `FISCAL_PILOT_BUSINESS_ID`, `FISCAL_PILOT_BRANCH_ID`, `FISCAL_PILOT_PERSONA_ID` y `FISCAL_PILOT_PERSONA_TOKEN`. La aplicación comprueba el entorno de producción y exige PostgreSQL. El modo de pruebas local debe estar desactivado.
5. Preparar un JSON privado con los campos de `Enrollment` en `scripts/enroll_fiscal_pilot.py`. Para ver el esquema, ejecutar `python -c "from scripts.enroll_fiscal_pilot import Enrollment; import json; print(json.dumps(Enrollment.model_json_schema(), indent=2))"`. El perfil contiene los datos verificados, los impuestos de las operaciones cubiertas y las dos series. El campo `reviewed_last_numbers` asocia cada serie con su último correlativo confirmado. El JSON no contiene contraseñas ni tokens.
6. Ejecutar desde el servidor `python -m scripts.enroll_fiscal_pilot perfil.json` para comprobar ámbito y numeración mediante `lastDocument`. Con esos datos confirmados, repetir con `--apply` para guardar emisor, revisión y series en una transacción. El operador queda en la revisión tributaria. Una discrepancia exige conciliarla antes de continuar.
7. En Ajustes → SUNAT, comprobar la conexión y conceder el permiso fiscal al cajero correspondiente. Mantener la emisión pausada durante la revisión de la primera venta real. En el pedido totalmente cobrado, con delivery final, abrir la vista previa y revisar el RUC del cliente, los productos, el servicio de entrega, la base, el IGV y el total. Se puede volver a abrir esta vista sin consumir un correlativo.
8. Antes de activar `FISCAL_PILOT_ISSUANCE_ENABLED=true`, comprobar los trabajos pendientes, las series exclusivas y la credencial de reemplazo. Esperar la aprobación expresa del encargado sobre la venta revisada. Una vez habilitado el envío, volver a abrir la vista previa y confirmar el comprobante desde ese pedido.

### Verificación y alta con el despliegue de Render

Render ejecuta `python -m scripts.isolated_pilot predeploy`. Con la emisión pausada aplica las migraciones y prepara el piloto. Con la emisión habilitada abre una transacción de solo lectura para verificar la base, el negocio, la sucursal y la revisión de Alembic. Si el código requiere una migración, el despliegue se detiene hasta que se pause la emisión y se aplique la migración.

En el servicio `escalar-fiscal-piloto-api`, `python -m scripts.isolated_pilot migrate` admite dos operaciones mientras la emisión está pausada.

- Para consultar la numeración, configurar `FISCAL_PILOT_VERIFY_SERIES=F901,B901`, sustituyendo los valores por las series elegidas de factura y boleta. La consulta tiene prioridad sobre un archivo de alta. Al completarse ambas consultas, el registro muestra el ambiente y los valores `lastNumber` y `suggestedNumber` de cada serie. Un `lastNumber` nulo indica ausencia de historial en APISUNAT. La exclusividad se coteja con los registros del restaurante.
- Para registrar el perfil revisado del paso 5, configurar `FISCAL_PILOT_VERIFY_SERIES=off` o retirar la variable y montar el archivo privado de Render `perfil-piloto.json` en `/etc/secrets`. La primera alta verifica ambas series e inscribe el perfil en una transacción. Tras el resultado `ENROLLED_ISSUANCE_PAUSED`, retirar el archivo. Repetir el despliegue con el mismo perfil conserva los correlativos y la revisión originales. Con el archivo ausente y la consulta desactivada, el despliegue omite esta operación fiscal.
- Si cambia el domicilio de un emisor ya inscrito, cotejarlo con el titular y la ficha fiscal. Con la emisión pausada, incluir en ese archivo `address_correction_from_version` con la versión actual del emisor. Corregir `profile.address` y `profile.ubigeo`. Si la fuente anterior cita otro domicilio, actualizar también `profile.verification_note`. El predeploy del piloto registra una nueva revisión atribuida al operador y responde `ADDRESS_CORRECTED_ISSUANCE_PAUSED`. Repetirlo con los mismos datos devuelve `ALREADY_ENROLLED`. Las series, la numeración y los comprobantes anteriores conservan sus valores.

## Seguimiento y archivos

La confirmación reserva la cobertura de la venta, el correlativo y el trabajo en PostgreSQL. El proceso web aloja un trabajador que reclama trabajos con bloqueo y vencimiento. Ante una respuesta perdida conserva el correlativo, consulta el resultado y deja la operación en revisión si no puede identificar el documento. Un reintento de pantalla debe usar la misma operación.

Al confirmar una boleta o factura, el POS vuelve a Pedidos en cuanto el servidor guarda la reserva. Se puede atender la siguiente venta mientras el servidor consulta a APISUNAT con el identificador del comprobante. El aviso de caja permite abrir el ticket de 80 mm cuando está disponible. También puede recuperarse desde el pedido.

Para imprimir durante el estado pendiente, el piloto coteja el XML firmado y el QR del ticket de APISUNAT con el comprobante reservado. La aceptación se actualiza por separado. Si los archivos llegan después de la aceptación, la impresión se habilita al estar disponibles. Un rechazo requiere revisión del encargado. Reabrir o descargar un ticket utiliza el comprobante existente.

Los archivos de producción y sus hashes se guardan en PostgreSQL. [Estados y archivos de APISUNAT](https://docs.apisunat.com/api-rest/documents) · [Consulta pública](https://apisunat.com/buscar)

## Impresión directa con QZ Tray en el piloto

El servicio aislado usa `QZ_PILOT_WRAP_KEY`, un secreto aleatorio propio generado y conservado en Render. Con la versión del firmador desplegada y esa variable configurada, ejecutar una vez `python -m app.pilot_qz_identity provision` en la Shell privada de **escalar-fiscal-piloto-api**. El comando comprueba el servicio, la base y la sucursal. Genera la pareja RSA en el servidor y conserva la privada cifrada en el esquema dedicado `escalar_qz` de la base del piloto. Devuelve únicamente la huella pública SHA-256. Repetir el comando valida la misma identidad.

Contrastar esa huella con Configuración → Impresión antes de activar la estación. Los reinicios reutilizan la identidad guardada. Conservar el secreto de cifrado entre despliegues y respaldar el esquema junto a la base. Si faltan datos o falla el descifrado, recuperar el secreto y registro correspondientes antes de volver a imprimir. Las credenciales de producción de APISUNAT y los correlativos se administran por separado.

## Pausa, restauración y reversión

### Retirada del piloto al integrar la facturación en el POS operativo

El alojamiento separado se conserva únicamente durante las pruebas. Al iniciar el paso al POS definitivo, el responsable del despliegue abre esta tarea y la cierra cuando se han retirado ambos recursos temporales de Render:

1. Pausar nuevas emisiones en el piloto. Identificar cada venta, reserva y trabajo pendiente, conciliar con APISUNAT y resolver cualquier envío de resultado desconocido antes de habilitar otro emisor para la misma operación.
2. Conservar una copia privada de la base, XML, CDR, PDF e historial. Verificar su restauración, los conteos y el acceso a los archivos. Registrar la última numeración utilizada por cada serie y cotejarla con APISUNAT.
3. Comprobar el acceso, descarga de comprobantes y numeración en el sistema definitivo. Mantener un solo proceso que reserve y envíe por cada serie. Realizar esta transición durante el despliegue autorizado.
4. Retirar el Blueprint temporal y sus recursos identificados: servicio `escalar-fiscal-piloto-api` (`srv-dc671aqjnfac73dshi3g`) y PostgreSQL `escalar-fiscal-piloto-db` (`dpg-dc670vijnfac73dsg9n0-a`). Antes de la eliminación definitiva de la base, presentar al titular la copia restaurada, el resultado de la conciliación y los dos nombres a retirar. La credencial exclusiva se retira cuando hayan terminado las consultas que la requieran. Cerrar también el acceso web temporal.
5. Verificar en Render que esos dos identificadores están retirados, anotar la hora de baja y comprobar en Usage/Billing el fin del consumo incremental del piloto. La última liquidación puede incluir el tiempo previo a la baja. El servicio operativo `escalar-ai-pos-api` queda fuera de esta operación. [Facturación de Render](https://render.com/docs/faq)

Pausar nuevas emisiones con `FISCAL_PILOT_ISSUANCE_ENABLED=false` y mantener `FISCAL_PILOT_ENABLED=true` para que continúen seguimiento y descarga. Inspeccionar los trabajos en revisión antes de habilitar nuevamente el envío. Tras restaurar PostgreSQL, arrancar siempre con la emisión pausada, comprobar los estados y cotejar las dos series con APISUNAT y con los registros posteriores al respaldo. Un documento de resultado incierto requiere conciliación humana.

Ante un fallo de publicación, restaurar el despliegue anterior de la web y de la API. Conservar la base, los archivos y las reservas de numeración. Para verificar una migración, comparar la revisión antes y después, los permisos del rol del servidor, RLS y los conteos del nuevo libro fiscal. Mantener las copias de seguridad y sus claves en almacenamiento privado.
