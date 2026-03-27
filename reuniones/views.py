# ========================================
# reuniones/views.py
# Vistas para OAuth User-Level (gratuito)
# ========================================

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.http import JsonResponse
from django.core.cache import cache
from django.core.exceptions import FieldDoesNotExist
from django.views.decorators.csrf import csrf_exempt

from .zoom_service import ZoomService
from .models import Reunion, Participante

from datetime import datetime
import json


# =====================================
# FUNCIONES AUXILIARES
# =====================================

def _guardar_tokens_zoom(request, token_data):
    """
    Guarda tokens en session y cache.
    Se guarda también en cache con llave simple para no romper
    tu ZoomService si internamente busca cache.get('zoom_access_token').
    """
    access_token = token_data.get('access_token')
    refresh_token = token_data.get('refresh_token')
    expires_in = int(token_data.get('expires_in', 3500) or 3500)

    if access_token:
        request.session['zoom_access_token'] = access_token
        cache.set('zoom_access_token', access_token, timeout=expires_in)

    if refresh_token:
        request.session['zoom_refresh_token'] = refresh_token
        cache.set('zoom_refresh_token', refresh_token, timeout=30 * 24 * 60 * 60)

    request.session.modified = True


def _zoom_autorizado(request):
    """
    Verifica si hay token de Zoom.
    Primero revisa session y luego cache.
    """
    access_token = request.session.get('zoom_access_token') or cache.get('zoom_access_token')

    if access_token and 'zoom_access_token' not in request.session:
        request.session['zoom_access_token'] = access_token
        request.session.modified = True

    return bool(access_token)


def _campo_creador_existe():
    try:
        Reunion._meta.get_field('creador')
        return True
    except FieldDoesNotExist:
        return False


def _creador_es_obligatorio():
    """
    True si el campo creador existe y NO acepta null.
    """
    try:
        field = Reunion._meta.get_field('creador')
        return not getattr(field, 'null', False)
    except FieldDoesNotExist:
        return False


def _validar_modelo_para_anonimos(request):
    """
    Si no hay login de Django pero el modelo exige creador obligatorio,
    avisamos claramente para que no truene al guardar.
    """
    if request.user.is_authenticated:
        return True

    if _creador_es_obligatorio():
        messages.error(
            request,
            '❌ Tu modelo Reunion tiene el campo "creador" obligatorio. '
            'Si vas a trabajar solo con OAuth de Zoom, cambia ese campo a null=True, blank=True '
            'y luego ejecuta makemigrations y migrate.'
        )
        return False

    return True


def _kwargs_creador(request):
    """
    Devuelve kwargs para usar en create/update_or_create según el estado del usuario.
    """
    if not _campo_creador_existe():
        return {}

    if request.user.is_authenticated:
        return {'creador': request.user}

    if _creador_es_obligatorio():
        raise ValueError(
            'El campo "creador" es obligatorio y el usuario no ha iniciado sesión en Django.'
        )

    return {'creador': None}


def _filtro_reuniones(request):
    """
    Filtro para listar/ver reuniones de manera segura.
    """
    if not _campo_creador_existe():
        return {}

    if request.user.is_authenticated:
        return {'creador': request.user}

    if _creador_es_obligatorio():
        # Si creador es obligatorio y no hay login, no mostramos nada
        return {'pk__in': []}

    return {'creador__isnull': True}


def _parse_zoom_datetime(value):
    """
    Convierte fechas de Zoom a datetime.
    Soporta formatos con Z y también ISO normal.
    """
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            return dt.replace(tzinfo=None)
        return dt
    except Exception:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')


# =====================================
# VISTAS DE AUTENTICACIÓN OAUTH
# =====================================

def zoom_login(request):
    """
    Redirige al usuario a la página de autorización de Zoom.
    Primera vez que el usuario autoriza la app.
    """
    zoom_service = ZoomService()
    authorization_url = zoom_service.get_authorization_url()
    return redirect(authorization_url)


def zoom_oauth_callback(request):
    """
    Callback de Zoom después de que el usuario autoriza.
    Recibe el código y lo intercambia por access token.
    """
    code = request.GET.get('code')

    if not code:
        messages.error(request, '❌ Error: No se recibió código de autorización')
        return redirect('inicio')

    try:
        zoom_service = ZoomService()
        token_data = zoom_service.exchange_code_for_token(code)

        _guardar_tokens_zoom(request, token_data)

        messages.success(request, '✅ Autorización exitosa. Ya puedes crear reuniones.')
        return redirect('inicio')

    except Exception as e:
        messages.error(request, f'❌ Error al autorizar: {str(e)}')
        return redirect('inicio')


def verificar_autorizacion(request):
    """
    API para verificar si ya hay token (usuario ya autorizó).
    Usado por JavaScript en el frontend.
    """
    return JsonResponse({'autorizado': _zoom_autorizado(request)})


# =====================================
# VISTAS PRINCIPALES
# =====================================

def inicio(request):
    """
    Página de inicio.
    Muestra botón de autorizar si no hay token.
    """
    tiene_token = _zoom_autorizado(request)

    filtros = _filtro_reuniones(request)
    total_reuniones = Reunion.objects.filter(**filtros).count()

    ahora = datetime.now()
    proximas_reuniones = Reunion.objects.filter(**filtros, fecha_inicio__gte=ahora).count()
    reuniones_pasadas = Reunion.objects.filter(**filtros, fecha_inicio__lt=ahora).count()

    context = {
        'autorizado': tiene_token,
        'total_reuniones': total_reuniones,
        'proximas_reuniones': proximas_reuniones,
        'reuniones_pasadas': reuniones_pasadas,
    }
    return render(request, 'reuniones/inicio.html', context)


def crear_reunion(request):
    """
    Vista para crear una reunión de Zoom.
    """
    if not _zoom_autorizado(request):
        messages.warning(request, '⚠️ Primero debes autorizar la aplicación con Zoom.')
        return redirect('zoom_login')

    if not _validar_modelo_para_anonimos(request):
        return redirect('inicio')

    if request.method == 'POST':
        try:
            # Obtener datos del formulario
            topic = request.POST.get('topic', '').strip()
            start_time = request.POST.get('start_time', '').strip()   # "2024-03-15T10:00"
            duration_raw = request.POST.get('duration', '0').strip()

            if not topic:
                raise ValueError('Debes escribir un título para la reunión.')

            if not start_time:
                raise ValueError('Debes seleccionar fecha y hora.')

            if not duration_raw:
                raise ValueError('Debes escribir la duración.')

            duration = int(duration_raw)

            # Convertir a formato ISO 8601
            start_date = request.POST.get('start_date', '').strip()
            start_time = request.POST.get('start_time', '').strip()

            if not start_date:
                raise ValueError('Debes seleccionar una fecha.')

            if not start_time:
                raise ValueError('Debes seleccionar una hora.')

            start_datetime_str = f"{start_date}T{start_time}"
            start_datetime = datetime.strptime(start_datetime_str, '%Y-%m-%dT%H:%M')
            start_time_iso = start_datetime.strftime('%Y-%m-%dT%H:%M:%S')

            # Crear reunión en Zoom
            zoom_service = ZoomService()
            meeting_data = zoom_service.crear_reunion(
                topic=topic,
                start_time=start_time_iso,
                duration=duration
            )

            # Guardar en base de datos
            reunion = Reunion.objects.create(
                titulo=topic,
                zoom_meeting_id=meeting_data['id'],
                join_url=meeting_data['join_url'],
                start_url=meeting_data.get('start_url', ''),
                fecha_inicio=start_datetime,
                duracion=duration,
                **_kwargs_creador(request)
            )

            messages.success(request, f'✅ Reunión "{reunion.titulo}" creada exitosamente.')
            return redirect('lista_reuniones')

        except Exception as e:
            messages.error(request, f'❌ Error al crear reunión: {str(e)}')

    return render(request, 'reuniones/crear_reunion.html')


def lista_reuniones(request):
    """
    Lista todas las reuniones creadas.
    """
    if not _zoom_autorizado(request):
        messages.warning(request, '⚠️ Primero debes autorizar la aplicación con Zoom.')
        return redirect('zoom_login')

    if not _validar_modelo_para_anonimos(request):
        return redirect('inicio')

    reuniones = Reunion.objects.filter(**_filtro_reuniones(request)).order_by('-fecha_inicio')

    context = {
        'reuniones': reuniones
    }
    return render(request, 'reuniones/lista_reuniones.html', context)


def detalle_reunion(request, reunion_id):
    """
    Muestra detalles de una reunión específica.
    """
    if not _zoom_autorizado(request):
        messages.warning(request, '⚠️ Primero debes autorizar la aplicación con Zoom.')
        return redirect('zoom_login')

    if not _validar_modelo_para_anonimos(request):
        return redirect('inicio')

    reunion = get_object_or_404(Reunion, id=reunion_id, **_filtro_reuniones(request))

    context = {
        'reunion': reunion
    }
    return render(request, 'reuniones/detalle_reunion.html', context)


def eliminar_reunion(request, reunion_id):
    if request.method != 'POST':
        messages.error(request, '❌ Método no permitido para eliminar reuniones.')
        return redirect('detalle_reunion', reunion_id=reunion_id)

    if not _zoom_autorizado(request):
        messages.warning(request, '⚠️ Primero debes autorizar la aplicación con Zoom.')
        return redirect('zoom_login')

    if not _validar_modelo_para_anonimos(request):
        return redirect('inicio')

    reunion = get_object_or_404(Reunion, id=reunion_id, **_filtro_reuniones(request))

    try:
        zoom_service = ZoomService()
        zoom_service.eliminar_reunion(reunion.zoom_meeting_id)

        titulo = reunion.titulo
        reunion.delete()

        messages.success(request, f'✅ Reunión "{titulo}" eliminada correctamente.')
    except Exception as e:
        messages.error(request, f'❌ Error al eliminar: {str(e)}')

    return redirect('lista_reuniones')


def sincronizar_reuniones(request):
    """
    Sincroniza reuniones desde Zoom API.
    Útil para obtener reuniones creadas directamente en Zoom.
    """
    if not _zoom_autorizado(request):
        messages.warning(request, '⚠️ Primero debes autorizar la aplicación con Zoom.')
        return redirect('zoom_login')

    if not _validar_modelo_para_anonimos(request):
        return redirect('inicio')

    try:
        zoom_service = ZoomService()
        meetings = zoom_service.listar_reuniones()

        count = 0
        for meeting in meetings:
            defaults = {
                'titulo': meeting.get('topic', 'Sin título'),
                'join_url': meeting.get('join_url', ''),
                'start_url': meeting.get('start_url', ''),
                'fecha_inicio': _parse_zoom_datetime(meeting['start_time']),
                'duracion': meeting.get('duration', 0),
                **_kwargs_creador(request)
            }

            Reunion.objects.update_or_create(
                zoom_meeting_id=meeting['id'],
                defaults=defaults
            )
            count += 1

        messages.success(request, f'✅ Sincronizadas {count} reuniones desde Zoom.')

    except Exception as e:
        messages.error(request, f'❌ Error al sincronizar: {str(e)}')

    return redirect('lista_reuniones')


@csrf_exempt
def zoom_webhook(request):
    """
    Endpoint que recibe notificaciones de Zoom
    URL pública: https://tudominio.com/api/zoom/webhook/
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'error': 'JSON inválido'}, status=400)

    event_type = payload.get('event')

    # Validación de URL de Zoom
    if event_type == 'endpoint.url_validation':
        plain_token = payload.get('payload', {}).get('plainToken')
        return JsonResponse({
            'plainToken': plain_token,
            'encryptedToken': plain_token  # luego lo puedes mejorar con hash real
        })

    # Participante se unió
    if event_type == 'meeting.participant_joined':
        meeting_id = payload.get('payload', {}).get('object', {}).get('id')
        participant_name = (
            payload.get('payload', {})
            .get('object', {})
            .get('participant', {})
            .get('user_name')
        )

        try:
            reunion = Reunion.objects.get(zoom_meeting_id=meeting_id)
            participante = Participante.objects.filter(
                reunion=reunion,
                nombre__icontains=participant_name
            ).first()

            if participante:
                participante.asistio = True
                participante.save()

        except Reunion.DoesNotExist:
            pass

    return JsonResponse({'status': 'success'}, status=200)