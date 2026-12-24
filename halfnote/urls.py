"""
Halfnote URL Configuration
Clean and simple routing for music review platform
"""

from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from music.search import discover_search
from . import views

urlpatterns = [
    # Admin
    path('admin/', admin.site.urls),

    # API (with and without /api/ prefix for compatibility)
    path('api/', views.api_root, name='api-root'),
    path('api/search/', discover_search, name='discover-search'),
    path('accounts/', include('accounts.urls')),
    path('music/', include('music.urls')),
    path('api/accounts/', include('accounts.urls')),
    path('api/music/', include('music.urls')),

    # React Frontend (catch-all for SPA, but exclude API and admin routes)
    re_path(r'^(?!api/)(?!admin/)(?!accounts/)(?!music/).*$', views.frontend, name='react-frontend'),
]

# Serve static and media files during development
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)