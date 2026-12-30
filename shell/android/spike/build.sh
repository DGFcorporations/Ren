#!/bin/bash
# Hermetic APK build using only the installed Android SDK — no gradle, no network.
set -e
SDK=~/Android/Sdk
BT=$SDK/build-tools/34.0.0
ANDROID_JAR=$SDK/platforms/android-34/android.jar
OUT=build
rm -rf $OUT && mkdir -p $OUT/classes $OUT/dex

echo "== aapt2 compile+link =="
$BT/aapt2 compile --dir res -o $OUT/compiled.zip
$BT/aapt2 link -o $OUT/base.apk --manifest AndroidManifest.xml \
  -I $ANDROID_JAR --java $OUT/gen $OUT/compiled.zip

echo "== javac =="
javac -source 17 -target 17 -cp $ANDROID_JAR -d $OUT/classes \
  $OUT/gen/com/dgf/wrenspike/R.java src/com/dgf/wrenspike/*.java 2>&1 | tail -3

echo "== d8 dex =="
$BT/d8 --lib $ANDROID_JAR --output $OUT/dex $OUT/classes/com/dgf/wrenspike/*.class 2>&1 | tail -2

echo "== packaging =="
cp $OUT/base.apk $OUT/wren-spike.apk
cd $OUT/dex && zip -qj ../wren-spike.apk classes.dex && cd ../..
if [ ! -f keystore.jks ]; then
  keytool -genkeypair -keystore keystore.jks -storepass wrenspike -keypass wrenspike \
    -alias spike -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Wren Spike" 2>/dev/null
fi
$BT/apksigner sign --ks keystore.jks --ks-pass pass:wrenspike --out wren-spike-signed.apk $OUT/wren-spike.apk
echo "== done =="
ls -la wren-spike-signed.apk | awk '{print "signed apk:", $5, "bytes"}'
