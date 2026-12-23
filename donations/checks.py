from django.conf import settings
from django.core.checks import Tags, Warning, register


@register(Tags.security, deploy=True)
def check_production_shared_cache_and_media(app_configs, **kwargs):
    """Warn in production deployment checks if per-process LocMemCache or app-served media is active."""
    warnings = []
    if not settings.DEBUG:
        default_cache = settings.CACHES.get('default', {})
        backend = default_cache.get('BACKEND', '')
        if backend.endswith('LocMemCache'):
            warnings.append(
                Warning(
                    "CACHES['default'] uses LocMemCache while DEBUG is False; login and password-reset rate-limit counters will not be shared across multiple workers or instances.",
                    hint="Set CACHE_BACKEND=redis with a valid REDIS_URL (or CACHE_BACKEND=database) for shared multi-worker rate limiting.",
                    id='donations.W001',
                )
            )
        if getattr(settings, 'SERVE_PUBLIC_MEDIA', False):
            warnings.append(
                Warning(
                    "SERVE_PUBLIC_MEDIA is True while DEBUG is False; configure your web server or object storage to serve public QR/payment media directly.",
                    hint="Set SERVE_PUBLIC_MEDIA=False in production unless Django explicitly proxies public media.",
                    id='donations.W002',
                )
            )
    return warnings
