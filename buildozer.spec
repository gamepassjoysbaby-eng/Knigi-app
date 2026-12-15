[app]
title = Книги
package.name = knigi
package.domain = org.knigi
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json,txt,ttf
version = 1.0
requirements = python3,kivy==2.3.0,pyjnius,android,pypdf
orientation = portrait
fullscreen = 0

# Разрешения на чтение и запись файлов (книг)
android.permissions = READ_EXTERNAL_STORAGE, WRITE_EXTERNAL_STORAGE

# Настройки Android SDK и NDK (исправляют ошибку сборки)
android.api = 33
android.minapi = 24
android.ndk = 25b
android.build_tools_version = 34.0.0
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
