"""
URL configuration for donationtrace project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
import re
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings

from donations import views as donation_views

urlpatterns = [
    path('admin/login/', donation_views.admin_login, name='admin_login'),
    path('admin/', admin.site.urls),
    path('login/', donation_views.user_login, name='login'),
    path('logout/', donation_views.user_logout, name='logout'),
    path('', include('donations.urls')),
]

media_prefix = settings.MEDIA_URL.lstrip('/')
urlpatterns += [
    re_path(rf'^{re.escape(media_prefix)}(?P<path>.*)$', donation_views.serve_media, name='serve_media'),
]
