# FishMon365

Aplicación web de monitoreo de calidad del agua. Recibe lecturas de la estación Heltec por HTTPS, las almacena en PostgreSQL y actualiza la interfaz automáticamente. No genera mediciones de simulación.

## Despliegue en Render

1. Crea un repositorio privado de GitHub llamado FishMon365 y sube los archivos de esta carpeta en su raíz.
2. En https://dashboard.render.com crea una base de datos PostgreSQL. Copia su **Internal Database URL**.
3. Crea un **Web Service**, vincula el repositorio y configura los siguientes campos:

| Campo | Valor |
| --- | --- |
| Name | fishmon365 |
| Language | Python 3 |
| Branch | main |
| Root Directory | vacío |
| Build Command | pip install -r requirements.txt |
| Start Command | uvicorn main:app --host 0.0.0.0 --port $PORT |
| Health Check Path | /api/health |

4. En Environment agrega estas variables:

| Variable | Valor |
| --- | --- |
| DATABASE_URL | Internal Database URL de PostgreSQL |
| DEVICE_API_KEY | Una clave aleatoria larga, compartida solo con el Heltec |
| ADMIN_PASSWORD | 123456 (contraseña inicial; cámbiala por una más fuerte desde el dashboard antes de uso público) |

5. Presiona Deploy Web Service. Abre la URL que Render asigne. La página y la API están en la misma dirección.

El acceso de lectura al dashboard es público. Las modificaciones de límites y el borrado de alertas requieren la contraseña del servidor; la recepción de mediciones requiere la clave del dispositivo. No incluyas las credenciales en el repositorio.

Para cambiar la contraseña, abre Alertas e historial, entra en Límites de referencia y despliega Cambiar contraseña. Introduce la contraseña actual, la nueva y su confirmación. La contraseña nueva debe tener entre 6 y 128 caracteres. Se almacena un hash con salt en la base de datos. ADMIN_PASSWORD solo inicializa la contraseña si todavía no hay una credencial guardada; reiniciar el servicio no restaura la contraseña inicial.

Los planes gratuitos de Render tienen límites y pueden suspenderse o expirar. Consulta https://render.com/docs/free antes de usarlos para monitoreo continuo.

## Contrato de recepción del Heltec

La estación recibe los valores del ESP32 de la boya y se conecta a una red Wi-Fi con internet. Envía una solicitud HTTPS POST a:

```
https://TU-SERVICIO.onrender.com/api/mediciones
```

Cabeceras:

```
Content-Type: application/json
X-API-Key: <DEVICE_API_KEY>
```

Ejemplo del formato (valores ilustrativos para una prueba local):

```json
{
  "dispositivo": "FM-01",
  "nivel": "middle",
  "profundidad_m": 1.5,
  "oxigeno_disuelto": 7.8,
  "temperatura": 12.5,
  "ph": 7.2,
  "turbidez": 8.4,
  "conductividad": 250.0
}
```

Los niveles válidos son surface, middle y bottom. Envía un mensaje por cada nivel realmente medido, con su profundidad real. Las unidades son mg/L, °C, pH, NTU y µS/cm. Si un sensor todavía no está disponible, omite su campo o envía null. Es necesaria al menos una medición válida. El servidor asigna la fecha UTC de recepción y devuelve HTTP 201 cuando se guarda correctamente. Las claves incorrectas devuelven 401 y los datos inválidos 422.

El Heltec debe validar el certificado TLS del servidor. La clave de dispositivo es distinta de la contraseña de configuración. No debe usarse una solicitud HTTP sin cifrar.

## Ejecutar localmente

Desde PowerShell en esta carpeta:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
$env:DEVICE_API_KEY = "clave-local-de-prueba"
$env:ADMIN_PASSWORD = "123456"
.\.venv\Scripts\python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Abre http://127.0.0.1:8000. Sin DATABASE_URL, se utiliza SQLite local. No subas esa base de datos a GitHub.

Desde otra terminal, prueba exclusivamente contra tu instancia local:

```powershell
$sample = @{
    dispositivo = "FM-01"
    nivel = "middle"
    profundidad_m = 1.5
    oxigeno_disuelto = 7.8
    temperatura = 12.5
    ph = 7.2
    turbidez = 8.4
    conductividad = 250
} | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/mediciones" -Method Post -ContentType "application/json" -Headers @{"X-API-Key"="clave-local-de-prueba"} -Body $sample
```

La página mostrará la lectura de media agua. Las otras profundidades permanecen sin datos hasta recibir sus propias mediciones.

## API

| Método | Ruta | Función |
| --- | --- | --- |
| GET | / | Dashboard |
| GET | /api/health | Estado del servidor |
| POST | /api/mediciones | Guardar una lectura |
| GET | /api/estado | Últimos 100 registros por nivel, límites y últimos 100 eventos |
| PUT | /api/limites | Guardar límites con contraseña y reevaluar alertas |
| PUT | /api/contrasena | Cambiar contraseña validando la anterior |
| POST | /api/alertas/limpiar | Limpiar historial de alertas con contraseña |
| GET | /api/exportar | Descargar todas las mediciones en CSV |
| GET | /docs | Documentación interactiva de la API |

La profundidad calculada en Comparación multinivel corresponde a las posiciones objetivo. Las tablas conservan la profundidad real reportada en cada medición. La página informa cuando no hay datos recientes (más de 60 segundos desde la última recepción). Los límites se guardan en el servidor, se aplican en gráficos y alertas y se mantienen al recargar. Las alertas se generan en el servidor incluso cuando el dashboard está cerrado. Las notificaciones del navegador requieren permiso y que la página permanezca abierta.

Los límites iniciales son valores configurables procedentes de la interfaz anterior. Deben validarse antes del uso operativo en criaderos.
