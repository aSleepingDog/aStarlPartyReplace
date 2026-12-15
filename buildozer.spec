[app]
title = 吉星派对APE外观替换器
package.name = aStralPartyReplace
package.domain = fans.aspdg

source.dir = .
source.include_exts = py,html,js,css,zip,png,jpg,webp,json,ini,csv,dkt,md,jar
source.include_patterns = package.zip,*.html,*.css,*.js

version = 1.0

p4a.bootstrap = sdl2

requirements = python3==3.13.0,hostpython3==3.13.0,kivy,pyjnius,android,pywebview==6.2.1,bottle,proxy_tools,typing_extensions

orientation = portrait
icon.filename = %(source.dir)s/icon.png

android.sdk_path = /root/.buildozer/android/platform/android-sdk
android.api = 33
android.minapi = 24
android.ndk = 26b
android.archs = arm64-v8a
android.accept_sdk_license = True
android.release_artifact = apk
android.extra_manifest_application_arguments = %(source.dir)s/android_app_attrs.xml

#android.add_jars = %(source.dir)s/lib/pywebview-android.jar,%(source.dir)s/lib/shizuku-provider.jar,%(source.dir)s/lib/shizuku-api.jar,%(source.dir)s/lib/shizuku-shared.jar
android.add_jars = %(source.dir)s/lib/pywebview-android.jar
android.gradle_dependencies = dev.rikka.shizuku:api:13.1.5, dev.rikka.shizuku:provider:13.1.5
android.enable_androidx = True

android.permissions = INTERNET, READ_MEDIA_IMAGES, READ_EXTERNAL_STORAGE, WRITE_EXTERNAL_STORAGE, MANAGE_EXTERNAL_STORAGE

[buildozer]
log_level = 2
