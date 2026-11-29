# Ejemplos del generador oficial APISUNAT

Observados el 7 de noviembre de 2026 en el generador JSON del portal, dentro de la empresa separada de DESARROLLO autorizada por el titular. Se utilizó el botón de generar JSON; no se emitieron documentos al capturarlos.

Fuentes: https://docs.apisunat.com/api-rest/generador-json y https://docs.apisunat.com/api-rest/personas/documentbody.

Estos archivos contienen solamente `documentBody`. Se retiró el sobre con personaId/personaToken. RUC, nombres y dirección se sustituyeron por datos sintéticos; los importes, claves, estructura y unidades observadas se conservaron. No contienen credenciales ni prueban aceptación tributaria.

- 01: factura al contado, con adquirente RUC y razón social. La variante sin dirección demuestra la omisión del domicilio del adquirente.
- 03: boleta; anónimo usa identificación `-`, número `00000000` y nombre `---`. DNI sin nombre usa identificación `1` y nombre `---`.
- 03 servicio: unidad `ZZ` observada en el selector Servicios; la descripción no cambió en el formulario y permanece como producto de prueba.
- 03 tasa 10,5 %: variante elegida explícitamente; el generador conservó su precio unitario neto anterior. Por ello sus precios unitarios no deben confundirse con una reconstrucción desde el total congelado del POS. La prueba comprueba estructura y conservación de importes, sin afirmar igualdad de esos precios unitarios.
- 07: nota de crédito, motivo 01 anulación de operación, vinculada a factura F001-00000001.
- 08: nota de débito, motivo 02 aumento en valor, vinculada a factura F001-00000001.

Los campos no observados no se deducen de estos ejemplos. El mapeador bloquea afectaciones20/30, tasas mixtas y otras variantes pendientes de contrato.

### Boleta del Nuevo RUS

El 28 de noviembre de 2026 se contrastaron cuatro ejemplos del generador de una empresa separada de Desarrollo con Nuevo RUS activado. Los datos del emisor y del producto se sustituyeron por valores sintéticos. Se conserva el `documentBody` sin las credenciales del sobre.

La operación `0113` conserva el importe íntegro de la venta en la base de cada concepto y en el total. El generador incluye el esquema técnico `1000/IGV/VAT`, afectación `10`, porcentaje y monto de impuesto cero. Las variantes cubren producto `NIU` con DNI inicial o DNI indicado sin nombre, venta sin documento y servicio `ZZ` sin documento. La representación del proveedor se comprueba por separado con el PDF del comprobante aceptado.

## SHA-256

- `official-03-nrus.json`: `fe27764dc0a147745e9187b2e47a05356cd429acbbefcd971522f955a7a47064`
- `official-03-nrus-dni.json`: `03cfca5cff3fd44d7349704ec2c8a0c00c94fd4427291abc7936ece255df97c0`
- `official-03-nrus-anonymous.json`: `d3da745c002424a78705a576e967d0dd495a99654d0431eb861732f046d1481d`
- `official-03-nrus-service.json`: `2efa83e1c68c81f836cf4b75457b5c9eb83090e5f75727d7598099082efd31c4`

- `official-01-no-customer-address.json`: `d4e269f011678eb7288ccbe23d6e3eb1cd6c74222d6b104bcbca19651c4828b0`
- `official-01.json`: `2d63172415b3b8630a503c423dabf83f0e80be4e60b3c6b70816b779c9179038`
- `official-03-anonymous.json`: `05f9ebe5a7a0cf25b091af9609c59d0d7fcad944d7abdd1d64c024acd35f3753`
- `official-03-dni-no-name.json`: `ff5ce90ee1cf229ce024399b923d33d2fb1799c16615231716335313611f3b03`
- `official-03-rate-10_5.json`: `3bb135a79dc4ce84b34edc15df401ebf49d8eb319ccae946de878d10e106fca4`
- `official-03-service.json`: `96f1fb75969e83a943f2838c59220add595c03cba59460554b9a0b8b8929d83e`
- `official-03.json`: `b2ea0677517e7ad692bb6acdc7ccdd0f0f1a1d6f00049755191c6f2c107a220c`
- `official-07.json`: `4ee28cb4f8f8b76371d80ff955077ab0da57504a41d7f4e068850cbfa9533f86`
- `official-08.json`: `71c0022c22f18321da8cb11deb5aaec9c179b39fa1f7bf5845b5773cc3d9b135`
