"""Materialize the reviewed FP6 native Android integration from authenticated files."""
import argparse
import datetime
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile

from . import carrier_data, firmware, firmware_release, safe_json, vendor_files
from .vendor import VendorError, encoded

ROOT = Path(__file__).resolve().parents[2]
SOURCE_INTERFACES = {
    'libdrm',
    # libkeymaster_messages is not listed: it is a C++ implementation library
    # that only the closed KeyMint HAL uses, so that HAL keeps the stock copy it
    # was built with (a source copy could change class layouts unnoticed). It
    # is installed on odm (ODM_LIBRARIES below).
    'android.hardware.gatekeeper-V1-ndk',
    'android.hardware.graphics.allocator-V1-ndk',
    'android.hardware.graphics.composer3-V2-ndk',
    'android.hardware.keymaster@3.0',
    'android.hardware.keymaster@4.0',
    'android.hardware.keymaster@4.1',
    'android.hardware.security.keymint-V3-ndk',
    'android.hardware.security.rkp-V3-ndk',
    'android.hardware.security.secureclock-V1-ndk',
    'android.hardware.security.sharedsecret-V1-ndk',
    # Qualcomm display stack, built from source so the code that handles every
    # app's buffers can be patched and hardened. The stock Android 14 composer
    # does not present under Android 17 without libsdmextension and is untested
    # with it.
    'libdisplayconfig.qti',
    'libdisplaydebug',
    'libdrmutils',
    'libgpu_tonemapper',
    'libgralloc.qti',
    'libgralloccore',
    'libgrallocutils',
    'libhistogram',
    'libqservice',
    'libsdedrm',
    'libsdmcore',
    'libsdmdal',
    'libsdmutils',
    'libvmmem',
    'vendor.display.config@2.0',
    'vendor.qti.hardware.display.composer3-V1-ndk',
    'vendor.qti.hardware.display.config-V5-ndk',
    'vendor.qti.hardware.display.config-V7-ndk',
    'vendor.qti.hardware.display.config-V11-ndk',
    'vendor.qti.hardware.display.demura-V1-ndk',
    'vendor.qti.hardware.display.mapper@2.0',
    'vendor.qti.hardware.display.mapper@3.0',
    'vendor.qti.hardware.display.mapper@4.0',
    'vendor.qti.hardware.display.mapperextensions@1.0',
    'vendor.qti.hardware.display.mapperextensions@1.1',
    'vendor.qti.hardware.display.mapperextensions@1.2',
    'vendor.qti.hardware.display.mapperextensions@1.3',
    # Sensors interfaces used by the stock Qualcomm sub-HAL, built from source
    # with the AOSP sensors multi-HAL (frozen HIDL/AIDL interfaces).
    'android.hardware.sensors@1.0',
    'android.hardware.sensors@2.0',
    'android.hardware.sensors@2.0-ScopedWakelock',
    'android.hardware.sensors@2.1',
    'android.hardware.sensors-V2-ndk',
    # AOSP radio, secure-element and netd interfaces linked by the stock radio
    # daemon, its data module and nicmd; built from source (vendor variants).
    'android.hardware.radio-V2-ndk',
    'android.hardware.radio.config-V2-ndk',
    'android.hardware.radio.data-V2-ndk',
    'android.hardware.radio.messaging-V2-ndk',
    'android.hardware.radio.modem-V2-ndk',
    'android.hardware.radio.network-V2-ndk',
    'android.hardware.radio.sap-V1-ndk',
    'android.hardware.radio.sim-V2-ndk',
    'android.hardware.radio.voice-V2-ndk',
    'android.hardware.radio@1.0',
    'android.hardware.radio@1.1',
    'android.hardware.radio@1.2',
    'android.hardware.radio@1.3',
    'android.hardware.radio@1.4',
    'android.hardware.radio@1.5',
    'android.hardware.radio@1.6',
    'android.hardware.secure_element-V1-ndk',
    'android.system.net.netd-V1-ndk',
    # AOSP seccomp helper through which qcrilNrd applies its stock policy.
    'libavservices_minijail',
    # Frozen AOSP Bluetooth HCI HIDL interfaces linked by the stock Qualcomm
    # HCI implementation and the device's own Bluetooth service.
    'android.hardware.bluetooth@1.0',
    'android.hardware.bluetooth@1.1',
    # AOSP NFC interfaces the stock Samsung NFC HAL and its implementation
    # (nfc_nci_sec.so) link, built from source (frozen AIDL V1 and HIDL 1.0-1.2).
    'android.hardware.nfc-V1-ndk',
    'android.hardware.nfc@1.0',
    'android.hardware.nfc@1.1',
    'android.hardware.nfc@1.2',
}
# Stable AIDL libraries a selected blob links that are built from the pinned
# Android tree instead of taken from the factory image (no stock row exists).
SOURCE_MODULE_DEPENDENCIES = {
    # Camera: AOSP camera AIDL interfaces, the HIDL
    # shims and the Qualcomm interface libraries the stock CamX/CHI link.
    'android.hardware.camera.common-V1-ndk',
    'android.hardware.camera.device-V2-ndk',
    'android.hardware.camera.metadata-V2-ndk',
    'android.hardware.camera.provider-V2-ndk',
    'libhidltransport',
    'libhwbinder',
    'vendor.qti.hardware.camera.offlinecamera-V1-ndk',
    'vendor.qti.hardware.camera.postproc@1.0',
    'vendor.qti.hardware.display.allocator@4.0',
    'vendor.qti.hardware.display.config-V2-ndk',
    # Display: thermal interfaces linked by the stock SDM
    # composition-strategy extension; the tree builds all three.
    'android.hardware.thermal-V1-ndk',
    'android.hardware.thermal@1.0',
    'android.hardware.thermal@2.0',
    # Media (hardware video encoders): the frozen Codec2 HIDL and bufferpool2
    # AIDL V1 interfaces, the minijail helper and the display-config V5
    # interface linked by the stock Qualcomm Codec2 service and its plugins.
    # The last two are also SOURCE_INTERFACES (their stock rows belong to
    # radio-ims-data and public-hal-services); listing them here admits the
    # media source-module edges without a component dependency on those lanes.
    'android.hardware.media.bufferpool2-V1-ndk',
    'android.hardware.media.c2@1.0',
    'android.hardware.media.c2@1.1',
    'android.hardware.media.c2@1.2',
    'libavservices_minijail',
    'vendor.qti.hardware.display.config-V5-ndk',
    # Data: the open replacements of the stock libnicm.so and libnicm_dsi.so, which the closed
    # libdsi_netctrl.so links. datad_selection.py drops the twelve stock files of nicmd and its libraries and
    # turns the two edges of libdsi_netctrl.so into source-module edges, and the tree builds both libraries
    # from hardware/diamaneos/datad with the stock sonames and every export the closed libraries import.
    'libnicm',
    'libnicm_dsi',
    # Fairphone Camera (stock TCL camera algorithm stack, App Store app for the FP6): the camera NDK for vendor
    # clients, which the algorithm service uses to read camera characteristics, and the sensor NDK bridge with
    # its sensor service interface, which the algorithm library and its scene detection plugin link.
    'android.frameworks.sensorservice@1.0',
    'libcamera2ndk_vendor',
    'libsensorndkbridge',
}
ACTIVATION={
 'android.hardware.gatekeeper-service-qti':('android.hardware.gatekeeper-service-qti.rc',None),
 'android.hardware.security.keymint-service-qti':('android.hardware.security.keymint-service-qti.rc','android.hardware.security.keymint-service-qti.xml'),
 # Not selected: the stock display colour service, a lazy IDisplayColor and
 # IDisplayPostproc server that platform apps could start. Nothing in this build
 # is a client. libsdm-disp-vndapis stays as its own root: the composer dlopens it.
 'vendor.qti.hardware.memtrack-service':('memtrack_qti.rc','memtrack_qti.xml'),
 'qseecomd':('qseecomd.rc',None),
 'thermal-engine-v2':('init_thermal-engine-v2.rc',None),
 # Not selected: Qualcomm's perf2 daemon (a root service), its client and
 # plugin libraries and their configuration. The device builds LineageOS's
 # libperfmgr power HAL and its own libqti-perfd-client for the stock camera
 # and SDM extension, which load the client by name (device power/).
 'rmt_storage':('vendor.qti.rmt_storage.rc',None),
 # Not selected: tftp_server and pd-mapper. The device builds the open
 # linux-msm tqftpserv and pd-mapper instead (device modem/modem.mk).
 # Stock starts these from its board-wide init.target.rc and init.qti.kernel.rc,
 # which are not selected; the FP6 device init.qcom.rc defines their services.
 'pm-service':(None,None),
 'pm-proxy':(None,None),
 # ssr_setup enables subsystem restart (recovery) for the modem and DSPs from
 # persist.vendor.ssr.restart_level; stock starts it from init.qcom.rc, which
 # is not selected. The FP6 device modem/init.modem.rc defines the service.
 'ssr_setup':(None,None),
 # sscrpcd starts the sensors protection domain on the ADSP; the sensors
 # multi-HAL itself is built from source (device.mk).
 'sscrpcd':('vendor.sensors.sscrpcd.rc',None),
 # Not selected: audioadsprpcd, which starts the audio protection domain on
 # the ADSP. The device builds it from Fairphone's published audio-ar source
 # with the same init file (audio/audio.mk).
 # Not selected: the stock GNSS HAL (IGnss v3) and its location libraries. The
 # device builds them from CodeLinaro source (device gnss/gnss.mk); only the
 # stock gps.conf, izat.conf (pinned derivations, GNSS_CONFIG_REWRITES) and
 # sap.conf stay.
 # The stock CamX/CHI camera provider (AIDL ICameraProvider/vendor_qti/0).
 'vendor.qti.camera.provider-service_64':('vendor.qti.camera.provider-service_64.rc','vendor.qti.camera.provider.xml'),
 # The QCRIL radio daemon declares only the services the device uses: the AOSP radio
 # HAL and the Qualcomm IMS, radio-config, call-audio (IQcRilAudio, served to
 # the device's own bridge) and LPA services.
 'qcrilNrd':('qcrilNrd.rc',('android.hardware.radio.config.xml','android.hardware.radio.data.xml',
                            'android.hardware.radio.messaging.xml','android.hardware.radio.modem.xml',
                            'android.hardware.radio.network.xml','android.hardware.radio.sim.xml',
                            'android.hardware.radio.voice.xml','vendor.qti.hardware.radio.ims.xml',
                            'vendor.qti.hardware.radio.qtiradioconfig.xml','vendor.qti.hardware.radio.am.xml',
                            'vendor.qti.hardware.radio.lpa.xml','vendor.qti.hardware.data.iwlandata.xml')),
 # Not selected: the stock Bluetooth HCI service. It links FM, ANT, SAR,
 # config-store and TPI libraries it never registers here; the device's own
 # service (bluetooth/service.cpp) registers the stock HCI implementation, a
 # runtime root, and the device manifest.xml declares IBluetoothHci 1.1.
 # Stock Samsung S3NRN4V NFC HAL (AIDL INfc/default); its rc also sets the
 # /dev/sec-nfc owner at boot.
 'android.hardware.nfc-service.sec':('nfc-service-sec.rc','nfc-service-sec.xml'),
 # Stock Qualcomm Codec2 video service (HIDL IComponentStore/default): the
 # hardware encoders, and the hardware decoders the user's choice allows
 # (MEDIA_CONFIG_REWRITES, MEDIA_HWDEC_COPIES). The device
 # media/init.fp6.media.rc starts it in group mediacodec only (not the stock
 # camera, mediadrm, drmrpc and system groups), and the device manifest.xml
 # declares only the default instance (the stock fragment also claims the
 # platform's software instance).
 'vendor.qti.media.c2@1.0-service':(None,None),
 # Stock TCL camera algorithm service (AIDL ITctCameraAlgoService/default) of the Fairphone Camera app. Stock
 # starts it at boot as system:system. The device camera/fpcamera.rc defines it instead: started on demand by
 # servicemanager, as its own user, in its own domain that only that app and cameraserver can reach. The
 # device manifest declares it.
 'cameraalgoservice':(None,None),
}

# Reviewed stock Java components outside vendor (bring-up). They keep
# the stock signature (presigned); their privileges come only from the device's
# privileged-permission allowlist, never from the DiamaneOS platform key.
# path -> (module name = install directory, privileged). Every privileged app
# needs a complete device allowlist entry (grants and denials).
STOCK_APPS = {
 # The coupled Qualcomm IWLAN and modem-certificate frontend, without CNE.
 # Privileged placement keeps their shared UID closed to new ordinary installs;
 # they request only normal permissions and receive no additional privileged grants.
 'vendor/app/IWlanService/IWlanService.apk':('IWlanService', True),
 'vendor/app/CACertService/CACertService.apk':('CACertService', True),
 'system_ext/priv-app/ims/ims.apk':('ims', True),
 # Not selected: QtiTelephonyService (the IQcRilAudio call-audio client). The
 # device's own call-audio bridge (device callaudio/) replaces it with the
 # normal permission MODIFY_AUDIO_SETTINGS instead of MODIFY_AUDIO_ROUTING.
 # Deferred: no inactive stock LPA or its download privileges are packaged.

}
# JNI libraries of the stock apps and the platform libraries they link.
STOCK_JNI = {
 'system_ext/lib64/libSurfaceUtil_jni.so':['libbinder', 'libc++', 'libc', 'libdl', 'libgui', 'libm', 'libnativehelper', 'libutils'],
 'system_ext/lib64/libimsmedia_jni.so':['libandroid', 'libbinder', 'libc++', 'libc', 'libcutils', 'libdl', 'libgui', 'liblog', 'libm', 'libnativehelper', 'libutils'],
 # Fairphone Camera (App Store, FP6): the JNI library the app declares (public.libraries-tct.txt) and the
 # algorithm service interface it links. Stock installs the interface library in /system/lib64. Here it is
 # read from there and installed next to the JNI library.
 'system_ext/lib64/libtctcameraalgo_jni.tct.so':['android.hardware.graphics.allocator-V2-ndk',
     'android.hardware.graphics.allocator@2.0', 'android.hardware.graphics.allocator@3.0',
     'android.hardware.graphics.allocator@4.0', 'android.hardware.graphics.common-V7-ndk',
     'android.hardware.graphics.mapper@2.0', 'android.hardware.graphics.mapper@3.0',
     'android.hardware.graphics.mapper@4.0', 'fp6_stock_system_ext_lib64_vendor.tcl.camera.algoservice-V2-ndk',
     'libandroid_runtime', 'libbase', 'libbinder_ndk', 'libc', 'libc++', 'libcamera_client', 'libcamera_metadata',
     'libcutils', 'libdl', 'libdl_android', 'libexif', 'libhidlbase', 'libjpeg', 'liblog', 'libm',
     'libnativewindow', 'libui', 'libutils', 'libvndksupport', 'libyuv', 'libz'],
 'system_ext/lib64/vendor.tcl.camera.algoservice-V2-ndk.so':['android.hardware.common-V2-ndk', 'libbinder_ndk',
     'libc', 'libc++', 'libdl', 'libm'],
}
# Data copied as is: shared-library jars (not on the boot class path, not
# preopted) and the permission XMLs that declare them. Reviewed one by one:
# SystemConfig gives system_ext and product permission XMLs full rights, so a
# selected XML may only map its library name to the jar listed here.
STOCK_LIBRARIES = {
 'system_ext/etc/permissions/qti_telephony_hidl_wrapper.xml':'system_ext/framework/qti-telephony-hidl-wrapper.jar',
 'system_ext/etc/permissions/qti_telephony_utils.xml':'system_ext/framework/qti-telephony-utils.jar',
 'product/etc/permissions/ims_ext_common.xml':'product/framework/ims-ext-common.jar',
 'system_ext/etc/permissions/extphonelib.xml':'system_ext/framework/extphonelib.jar',
}
# The Fairphone Camera's public library list names only its JNI library (libtctcameraalgo_jni.tct.so), which
# apps reach only by declaring it, as that app does.
STOCK_DATA = set(STOCK_LIBRARIES) | set(STOCK_LIBRARIES.values()) | {'product/etc/apns-conf.xml',
                                                                    'system_ext/etc/public.libraries-tct.txt'}
# Reviewed stock vendor APEXes, each bound to the exact stock file. An APEX is
# installed whole under its stock file name with Soong prebuilt_apex, which
# keeps the stock container and payload signatures; the module is named after
# the APEX. Its service, init file, VINTF fragment and file labels are inside
# the package, so other bytes need a new review here and of the payload rule
# in config/fp6-image-checks.json. Any other vendor/apex path is refused.
STOCK_APEXES = {
 # Widevine DRM HAL (IDrmFactory/widevine) with its init file, VINTF fragment
 # and own libcrypto. The device init file (media/init.fp6.drm.rc) runs it with
 # its built-in software protection, or with the hardware-backed library, which
 # stock keeps outside the package in /vendor/lib64 as liboemcrypto.so. Here
 # that name is a device library in front of it (OEMCRYPTO_LIBRARY).
 'vendor/apex/com.google.android.widevine.nonupdatable.apex': {
  'name': 'com.google.android.widevine', 'bytes': 4284416,
  'sha256': '008e4037a9176952a41fe69e78d485d317cd874632bd2c0ad12869f3cd2c879a',
  'metadata': {'uid': 0, 'gid': 0, 'mode': 0o644, 'selinux': 'u:object_r:vendor_apex_file:s0',
               'capabilities_hex': ''}},
}
# Stock vendor libraries whose name is also an AOSP vendor-available library.
# Soong defines an install rule for every variant in the tree, so a stock copy
# in /vendor/lib64 collides with the AOSP one at the same path. These go to
# /odm/lib64 instead, which the vendor and sphal linker namespaces search before
# /vendor/lib64, so their stock consumers still load the stock copy.
# The Codec2 framework libraries are the Android 14 builds the Qualcomm codec
# plugins were built against; the Android 17 ones are not ABI compatible.
ODM_LIBRARIES = {'libkeymaster_messages',
                 'libcodec2_hidl@1.0', 'libcodec2_hidl@1.1', 'libcodec2_hidl@1.2',
                 'libcodec2_hidl_plugin', 'libcodec2_vndk',
                 'libstagefright_aidl_bufferpool2', 'libstagefright_bufferpool@2.0.1'}
PARTITIONS = {'system_ext': ('system_ext_specific', '$(TARGET_COPY_OUT_SYSTEM_EXT)'),
              'product': ('product_specific', '$(TARGET_COPY_OUT_PRODUCT)')}


def notice_license(partition):
    return 'fp6_selected_stock_notices' + ('' if partition == 'vendor' else '_' + partition)


# Stock libraries that source-built modules link by library name, so they are
# rendered under that name instead of the fp6_stock_ one: the AudioReach graph
# services (Fairphone published only their headers), the tuning server and the
# voice UI interface, linked by the source-built PAL, AGM and AGM HIDL service
# (device audio/). Their own stock dependencies keep the fp6_stock_ names.
# liboemcry_fp is the stock Widevine library, linked by the device's
# liboemcrypto (OEMCRYPTO_LIBRARY).
SOURCE_LINKED_STOCK = {'libar-gsl', 'libats', 'liblx-osal', 'libvui_intf', 'liboemcry_fp'}


def module(path):
    if path.startswith('vendor/lib64/') and path.count('/') == 2:
        stem = Path(path).name.removesuffix('.so')
        if stem in SOURCE_LINKED_STOCK:
            return stem
    return 'fp6_stock_' + path.replace('/', '_').removesuffix('.so')


def blueprint(kind, properties):
    def value(item):
        if isinstance(item, dict):
            return '{ ' + ', '.join(k + ': ' + value(v) for k, v in item.items()) + ', }'
        return json.dumps(item)
    return kind + ' {\n' + ''.join('    ' + k + ': ' + value(v) + ',\n'
                                  for k, v in properties.items()) + '}\n\n'


# Passthrough HAL libraries whose VINTF declaration makes them discoverable.
# Without hwservicemanager, HIDL resolves passthrough HALs only through VINTF.
# vendor.qti.hardware.camera.offlinecamera-service-impl is installed without
# its stock declaration (vendor.qti.camera.offlinecamera-impl.xml): the CHI
# override and libchifeature2 link it, but nothing uses the offline camera
# service it registers, and without a declaration servicemanager refuses the
# registration. The library logs the refusal and the provider carries on.
LIBRARY_VINTF = {}
# Non-ELF data the stock CamX reads from /vendor/lib64 (sensor modules, tuning,
# flash/face-detection tables, BitML networks). Copied as is; generate()
# rejects ELF content under these paths.
LIB64_DATA = (
    re.compile(r'vendor/lib64/camera/[A-Za-z0-9_.]+\.bin'),
    re.compile(r'vendor/lib64/bm4d73v02s12n[0-9]{2}\.bin'),
)
# Hexagon (DSP) libraries loaded over FastRPC. Installed with Soong
# prebuilt_rfsa into /vendor/lib/rfsa/adsp, which the stock FastRPC loader
# searches (libcdsprpc/libadsprpc path strings); the stock
# /vendor/lib64/rfs/dsp copies move there because no Soong type installs to
# that directory and PRODUCT_COPY_FILES rejects ELF files.
DSP_DIRECTORIES = ('vendor/lib/rfsa/adsp/', 'vendor/lib64/rfs/dsp/')
DSP_MACHINE_MAGIC = b'\x7fELF\x01\x01\x01\x00'  # ELF32 little-endian (QDSP6, e_machine 164)
RUNTIME_EDGE = 'selected-stock-runtime'

# Stable AIDL interface versions that selected stock libraries link but that
# cannot be link dependencies here: Android 17's libui links allocator V2, the
# stock camera libraries (built against Android 14) link V1, and Soong rejects
# a module whose dependency graph reaches two versions of one interface. The
# link is dropped from the stock modules that have it, their ELF check is
# skipped, and the vendor library is installed as its own package, so both
# versions are on the device as in stock.
RUNTIME_ONLY_AIDL = {'android.hardware.graphics.allocator-V1-ndk'}
# Stock blobs built against the NDK import libnativewindow's AHardwareBuffer
# functions with the symbol version LIBNATIVEWINDOW. The vendor variant of
# libnativewindow (an LLNDK stub) has no symbol versions, so Soong's ELF check
# cannot resolve them, while the runtime library defines that version. The
# imports are reviewed against the stock LLNDK 34 export list (vendor-elf.json);
# only the ELF check of these blobs is skipped.
VERSIONED_LLNDK_IMPORTS = {
    'vendor/lib64/libTclAISuperfine.so': 'libnativewindow LIBNATIVEWINDOW',
    'vendor/lib64/libTclImage_ImageEngine.so': 'libnativewindow LIBNATIVEWINDOW',
}

# One DT_NEEDED name of a stock blob renamed to a source-built device module
# of the same name length; input and output bytes are pinned.
# - The colour manager was built against the Android 14 VNDK tinyxml2, whose
#   Android 17 ABI differs: it links an old-ABI copy (device compat module).
# - The camera provider links the seccomp loader (device camera/seccomp) in
#   place of libhardware, which the loader and camx.provider-impl.so link, so
#   nothing else changes. The loader's constructor runs before the provider's
#   main(), so before CamX loads; without it the provider does not start.
NEEDED_REWRITES = {
 'vendor/lib64/libsnapdragoncolor-manager.so': {
  'needed': 'libtinyxml2.so', 'replacement': 'libtxml2v34.so', 'module': 'libtxml2v34',
  'source_sha256': '4dc7d62f31fe382e134e658cbcec27cc2d78a70d2078db1edd3747236440d4fe',
  'sha256': 'c740a6d64a06e21619e23c2371790bb9845e43de4bb2f920fcf96a169e6aafaf',
  'reason': 'Use the Android 14 tinyxml2 ABI (libtxml2v34) instead of libtinyxml2.so'},
 'vendor/bin/hw/vendor.qti.camera.provider-service_64': {
  'needed': 'libhardware.so', 'replacement': 'libcamxjail.so', 'module': 'libcamxjail',
  'source_sha256': '751fa24b9d44a790a2594828c5aaa2a9e98f1a2a7734cf7cd103023893031f6a',
  'sha256': 'fcec163779acab018729a028fec7ed9d431a2355bc0b714a3911b62367c890ff',
  'reason': 'Load the seccomp loader (libcamxjail, which links libhardware) before the provider starts'},
 # Hardware video encoders (device compat/codec2-v34):
 # - libcodec2_vndk allocates Android 14's 256-byte GraphicBuffer itself;
 #   Android 17 libui's constructor expects 3376 bytes and would overflow the
 #   codec service's heap. Its six GraphicBuffer imports bind to uiv34's
 #   Android 14 sized one (GRAPHICBUFFER_V34_SYMBOLS), which fails closed
 #   unless hardware video decoding is on and then wraps Surface buffers as
 #   Android 14 does. uiv34 links the real libui for every other symbol.
 # - libcodec2_hidl@1.0-1.2 need GraphicBufferSource::getHGraphicBufferProducer,
 #   which Android 17 lacks (same class layout); the compat helper adds it.
 # Both keep the original library in shared_libs (keep_link): Soong's ELF check
 # resolves their other imports only against the listed libraries.
 # Hardware video codec service: the device's seccomp filter and codec gate
 # (media/seccomp) links libavservices_minijail (keep_link) and precedes it
 # and libcodec2_hidl@1.2 in the dependency order, so the service's
 # SetUpMinijail and Codec2 ComponentStore constructor calls reach the gate.
 # It installs DiamaneOS's filter (and the stock one on top), checks the codec
 # configuration (the Qualcomm library registers every codec when it cannot
 # read it) and builds the store around a filter that offers only the codecs
 # this boot allows, or none; the store always registers. Without the gate the
 # service does not start.
 'vendor/bin/hw/vendor.qti.media.c2@1.0-service': {
  'needed': 'libavservices_minijail.so', 'replacement': 'libc2hwjail_avservices.so',
  'module': 'libc2hwjail_avservices', 'keep_link': True,
  'source_sha256': '43e2535ccea69a64c7743559ed4e85920395c257d2aec25f82535059745e8da9',
  'sha256': '5e823841aa5a420d27bea9ca0597a9a4cbd0dcbcfaace618a853eda3dcc5ae4a',
  'reason': 'Install the seccomp filter and offer only the allowed codecs (libc2hwjail_avservices, '
            'links libavservices_minijail) in the codec service'},
 'vendor/lib64/libcodec2_vndk.so': {
  'needed': 'libui.so', 'replacement': 'uiv34.so', 'module': 'uiv34',
  'symbols': 'GRAPHICBUFFER_V34_SYMBOLS', 'keep_link': True,
  'source_sha256': 'f1d104621b5575f6603fa6779b55548034c2b11be85e6fcd47bffb2afc199e5d',
  'sha256': 'ae840358c2b8ad2aed69d816b7896603bab1ffe2e9af57c964163de2faf34c1f',
  'reason': 'Bind the Android 14 sized GraphicBuffer and mapper entry points (uiv34, links libui) instead of libui.so'},
 'vendor/lib64/libcodec2_hidl@1.0.so': {
  'needed': 'libstagefright_bufferqueue_helper.so', 'replacement': 'libstagefright_bqhelper_v34compat.so',
  'module': 'libstagefright_bqhelper_v34compat', 'keep_link': True,
  'source_sha256': 'f77c0f4abfcc8b3e6ffcd5cfde19babd377aa5bd6bc933f9c2e4663afb1dede2',
  'sha256': 'bf3868b031c5242e1ffd8e064faff6287322212fbf7c81195953347c28d69519',
  'reason': 'Add the Android 14 GraphicBufferSource::getHGraphicBufferProducer entry point '
            '(libstagefright_bqhelper_v34compat, links the helper) instead of libstagefright_bufferqueue_helper.so'},
 'vendor/lib64/libcodec2_hidl@1.1.so': {
  'needed': 'libstagefright_bufferqueue_helper.so', 'replacement': 'libstagefright_bqhelper_v34compat.so',
  'module': 'libstagefright_bqhelper_v34compat', 'keep_link': True,
  'source_sha256': '8c637bfdff0f59802dba11ba493c0f014cf9a16163839312a26616e2a3329010',
  'sha256': 'a5246ffd6080415159089c38477fb2390d30de8f28d9833cf63470b8e9b052c8',
  'reason': 'Add the Android 14 GraphicBufferSource::getHGraphicBufferProducer entry point '
            '(libstagefright_bqhelper_v34compat, links the helper) instead of libstagefright_bufferqueue_helper.so'},
 'vendor/lib64/libcodec2_hidl@1.2.so': {
  'needed': 'libstagefright_bufferqueue_helper.so', 'replacement': 'libstagefright_bqhelper_v34compat.so',
  'module': 'libstagefright_bqhelper_v34compat', 'keep_link': True,
  'source_sha256': '9d87cc30c7eeec29eaca509a8910d93bf331fa588fc7cc831b2a36cb04d0a2ae',
  'sha256': '02076417238b400cdf4eb456b99cf1423fc87acd0e60859f2ec9ddc3222d574c',
  'reason': 'Add the Android 14 GraphicBufferSource::getHGraphicBufferProducer entry point '
            '(libstagefright_bqhelper_v34compat, links the helper) instead of libstagefright_bufferqueue_helper.so'},
 # Lens distortion node of the two combined cameras (Fairphone's
 # com.fp.node.distortion, loaded into the camera provider): built against
 # Android 14 like libcodec2_vndk, it allocates 256 bytes for each of its two
 # working GraphicBuffers, which Android 17 libui's constructor would overflow
 # in the provider's heap. Its three GraphicBuffer imports bind to uiv34's
 # Android 14 sized one (GRAPHICBUFFER_V34_NODE_SYMBOLS). No keep_link: they
 # are its only libui imports, so Soong's ELF check needs only uiv34 listed;
 # libundistort.so, which the node links, imports no libui symbol.
 'vendor/lib64/camera/components/com.fp.node.distortion.so': {
  'needed': 'libui.so', 'replacement': 'uiv34.so', 'module': 'uiv34',
  'symbols': 'GRAPHICBUFFER_V34_NODE_SYMBOLS',
  'source_sha256': '2f4766d5a88fdf8c5cf20c29982a36fe983d517208b1ca5df762bfedbca277c0',
  'sha256': '7e0c1457789504c9d0765ec325ffa8cb161c11b7a055cb63dae4a75d43424bb4',
  'reason': 'Bind the Android 14 sized GraphicBuffer constructor, lockYCbCr and unlock (uiv34) instead of libui.so'},
 # Stock TCL camera algorithm stack of the Fairphone Camera app (App Store, FP6): built against Android 14,
 # these three allocate 256 bytes for each GraphicBuffer they construct, which Android 17 libui's constructor
 # would overflow (it did, in the service, under hardened_malloc). Their GraphicBuffer imports bind to uicam
 # (device compat/tcl-camera-v34), an Android 14 sized class backed by AHardwareBuffers that links no libui.
 # No keep_link: these are their only libui imports.
 'vendor/bin/hw/cameraalgoservice': {
  'needed': 'libui.so', 'replacement': 'uicam.so', 'module': 'uicam',
  'symbols': 'GRAPHICBUFFER_CAM_SERVICE_SYMBOLS',
  'source_sha256': '6ffa9ba9bcc5898674ca0d15314e27eb949952c367bbf60c9cf3b1da9f730fd5',
  'sha256': '2488c7c9043e66f57073568d6b4e286216d35a698ab0d4a3d5f6dba0dac021f6',
  'reason': 'Bind the Android 14 sized GraphicBuffer handle constructor, locks, unlock and toAHardwareBuffer '
            '(uicam) instead of libui.so'},
 'vendor/lib64/libtctcameraalgo.so': {
  'needed': 'libui.so', 'replacement': 'uicam.so', 'module': 'uicam',
  'symbols': 'GRAPHICBUFFER_CAM_ALGO_SYMBOLS',
  'source_sha256': '2bbe8ab62e29251bee8edba2521a00b67fa57c2870a55df680d1fad2f1025000',
  'sha256': 'f36b1d57b154eb1664c88b35788dce1233e81037917f01c7fd4ba88de1fb617c',
  'reason': 'Bind the Android 14 sized GraphicBuffer constructor, lockAsync, unlock, initCheck and '
            'fromAHardwareBuffer (uicam) instead of libui.so'},
 'vendor/lib64/com.tct.cameraalgo.distortion.so': {
  'needed': 'libui.so', 'replacement': 'uicam.so', 'module': 'uicam',
  'symbols': 'GRAPHICBUFFER_CAM_DISTORTION_SYMBOLS',
  'source_sha256': 'a89ec6a3a2c4e9326d089cf844081c80ddf8b3e5ee39f3d5cb883d3811bb3d75',
  'sha256': 'c14527c377450b3dc940b53d7444dc7a9167affe2dbefcbbbd1b82181d14a1d7',
  'reason': 'Bind the Android 14 sized GraphicBuffer constructor, lockYCbCr and unlock (uicam) instead of libui.so'},
}

# The android::GraphicBuffer symbols the stock libcodec2_vndk imports from libui
# and constructs at the Android 14 size, renamed to a 13-character name only the
# uiv34 compat defines (GraphicBuffer and GraphicBufV34 are both 13 characters,
# so every Itanium length prefix stays valid and the strings keep their length).
# Only these six undefined symbols are renamed; the library's own defined
# sp<GraphicBuffer> template symbols keep their names.
GRAPHICBUFFER_V34_SYMBOLS = (
    ('_ZN7android13GraphicBufferC1Ev',
     '_ZN7android13GraphicBufV34C1Ev'),
    ('_ZN7android13GraphicBufferC1EPK13native_handleNS0_16HandleWrapMethodEjjijmj',
     '_ZN7android13GraphicBufV34C1EPK13native_handleNS0_16HandleWrapMethodEjjijmj'),
    ('_ZNK7android13GraphicBuffer9initCheckEv',
     '_ZNK7android13GraphicBufV349initCheckEv'),
    ('_ZN7android13GraphicBuffer17toAHardwareBufferEv',
     '_ZN7android13GraphicBufV3417toAHardwareBufferEv'),
    ('_ZN7android13GraphicBuffer19fromAHardwareBufferEP15AHardwareBuffer',
     '_ZN7android13GraphicBufV3419fromAHardwareBufferEP15AHardwareBuffer'),
    ('_ZN7android13GraphicBuffer19fromAHardwareBufferEPK15AHardwareBuffer',
     '_ZN7android13GraphicBufV3419fromAHardwareBufferEPK15AHardwareBuffer'),
)
# The android::GraphicBuffer symbols the stock lens distortion node imports
# from libui, renamed the same way: the constructor that allocates a buffer
# (width, height, format, usage, requestor name), lockYCbCr and unlock. They
# are the node's only libui imports, and it defines no GraphicBuffer symbol.
GRAPHICBUFFER_V34_NODE_SYMBOLS = (
    ('_ZN7android13GraphicBufferC1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE',
     '_ZN7android13GraphicBufV34C1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE'),
    ('_ZN7android13GraphicBuffer9lockYCbCrEjP13android_ycbcr',
     '_ZN7android13GraphicBufV349lockYCbCrEjP13android_ycbcr'),
    ('_ZN7android13GraphicBuffer6unlockEv',
     '_ZN7android13GraphicBufV346unlockEv'),
)
# The android::GraphicBuffer symbols the three stock TCL camera algorithm binaries import from libui,
# renamed to android::GraphicBufCam, which only uicam defines (13 characters, as GraphicBuffer). They are each
# binary's only libui imports, and none of them defines a GraphicBuffer symbol.
# - cameraalgoservice wraps the buffers the app sends it (CLONE_HANDLE, and TAKE_HANDLE once), locks them and
#   hands their AHardwareBuffer on.
GRAPHICBUFFER_CAM_SERVICE_SYMBOLS = (
    ('_ZN7android13GraphicBufferC1EPK13native_handleNS0_16HandleWrapMethodEjjijmj',
     '_ZN7android13GraphicBufCamC1EPK13native_handleNS0_16HandleWrapMethodEjjijmj'),
    ('_ZN7android13GraphicBuffer9lockAsyncEjPPviPiS3_',
     '_ZN7android13GraphicBufCam9lockAsyncEjPPviPiS3_'),
    ('_ZN7android13GraphicBuffer14lockAsyncYCbCrEjP13android_ycbcri',
     '_ZN7android13GraphicBufCam14lockAsyncYCbCrEjP13android_ycbcri'),
    ('_ZN7android13GraphicBuffer6unlockEv',
     '_ZN7android13GraphicBufCam6unlockEv'),
    ('_ZN7android13GraphicBuffer17toAHardwareBufferEv',
     '_ZN7android13GraphicBufCam17toAHardwareBufferEv'),
)
# - libtctcameraalgo.so allocates BLOB working buffers and reads an AHardwareBuffer's reference count for a log line.
GRAPHICBUFFER_CAM_ALGO_SYMBOLS = (
    ('_ZN7android13GraphicBufferC1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE',
     '_ZN7android13GraphicBufCamC1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE'),
    ('_ZN7android13GraphicBuffer9lockAsyncEjPPviPiS3_',
     '_ZN7android13GraphicBufCam9lockAsyncEjPPviPiS3_'),
    ('_ZN7android13GraphicBuffer6unlockEv',
     '_ZN7android13GraphicBufCam6unlockEv'),
    ('_ZNK7android13GraphicBuffer9initCheckEv',
     '_ZNK7android13GraphicBufCam9initCheckEv'),
    ('_ZN7android13GraphicBuffer19fromAHardwareBufferEP15AHardwareBuffer',
     '_ZN7android13GraphicBufCam19fromAHardwareBufferEP15AHardwareBuffer'),
)
# - the distortion plugin allocates NV21 working buffers.
GRAPHICBUFFER_CAM_DISTORTION_SYMBOLS = (
    ('_ZN7android13GraphicBufferC1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE',
     '_ZN7android13GraphicBufCamC1EjjijNSt3__112basic_stringIcNS1_11char_traitsIcEENS1_9allocatorIcEEEE'),
    ('_ZN7android13GraphicBuffer9lockYCbCrEjP13android_ycbcr',
     '_ZN7android13GraphicBufCam9lockYCbCrEjP13android_ycbcr'),
    ('_ZN7android13GraphicBuffer6unlockEv',
     '_ZN7android13GraphicBufCam6unlockEv'),
)
SYMBOL_RENAMES = {'GRAPHICBUFFER_V34_SYMBOLS': GRAPHICBUFFER_V34_SYMBOLS,
                  'GRAPHICBUFFER_V34_NODE_SYMBOLS': GRAPHICBUFFER_V34_NODE_SYMBOLS,
                  'GRAPHICBUFFER_CAM_SERVICE_SYMBOLS': GRAPHICBUFFER_CAM_SERVICE_SYMBOLS,
                  'GRAPHICBUFFER_CAM_ALGO_SYMBOLS': GRAPHICBUFFER_CAM_ALGO_SYMBOLS,
                  'GRAPHICBUFFER_CAM_DISTORTION_SYMBOLS': GRAPHICBUFFER_CAM_DISTORTION_SYMBOLS}


# Stock blobs whose call to one import is pointed at another import of the
# same library (redirect_import); input and output bytes are pinned.
# - The Fairphone Camera's JNI library looks up the TCL algorithm service with
#   AServiceManager_getService, which only polls for five seconds and never
#   starts a lazy service: stock starts the service at boot. Here the service
#   is lazy, started by servicemanager for the app's first lookup, so it does
#   not hold its memory (about 60 MB) for users who never open the app.
#   AServiceManager_waitForService has the same signature, is already imported
#   by the library and starts a declared lazy service. getAlgoService() is the
#   only caller of AServiceManager_getService in the library.
IMPORT_REDIRECTS = {
 'system_ext/lib64/libtctcameraalgo_jni.tct.so': {
  'from': 'AServiceManager_getService', 'to': 'AServiceManager_waitForService',
  'source_sha256': '3be8ea3c7196c1161363498aa5866d079f2a3a9ef8f6fbd782dd3511deed1f66',
  'sha256': '47903fdd63341b7d0c77c70a7d1fc40ac2c32db20388fed96e3014c1472fdc80',
  'reason': 'Start the lazy TCL algorithm service on the app\'s first lookup '
            '(AServiceManager_waitForService in place of AServiceManager_getService)'},
}


# Stock blobs in which a path string is renamed in place (rewrite_string);
# input and output bytes are pinned.
# - The ANC HDR adapters of the Fairphone Camera's algorithm service open the
#   OpenCL runtime by path or name. The runtime is installed as fpcOpenCL.so
#   (OPENCL_RUNTIME), not libOpenCL.so, so that CamX in the camera provider,
#   whose AWB, OpenCV and registration libraries look for libOpenCL.so, keeps
#   running without OpenCL. SELinux cannot keep a vendor library from other
#   vendor processes (a platform neverallow requires vendor_file_type for code).
STRING_REWRITES = {
 'vendor/lib64/libanc_hdr_adapter_%s.so' % camera: {
  'from': 'libOpenCL.so', 'to': 'fpcOpenCL.so', 'count': 4,
  'source_sha256': source, 'sha256': result,
  'reason': 'Open the OpenCL runtime as fpcOpenCL.so, which only the algorithm service looks for'}
 for camera, source, result in [
  ('front_main', 'dc519c827a9a91264f9db36c2631a69ef2998543e887cb8c8e07587e5cae1728',
   '7edbb222a763b641718946633a0388b37429e00f00ae06852214d3e7ef2fb6ff'),
  ('rear_main', '4f9267fdac530c35b5da4cd1908ca6758e4f7e33da64059565a94c154a0ff04a',
   '5d646b35c2cf2ac2db0f7eb01fd98f3d52e1c9180414b6f0c4310ccbb1ea39ef'),
  ('rear_uw', '6d0459c35c83a43a92275e3971ff6b437c92dda4594b9873c1a43a401778c74c',
   '8a53f0abbdffc46766affb81c94f840436fbd66df8d76b2f1d2a1c0e9f36c02d')]}
# The OpenCL runtime's install path (its SONAME stays libOpenCL.so, so Soong's
# ELF check, which compares it with the file name, is skipped for it).
OPENCL_RUNTIME = 'vendor/lib64/fpcOpenCL.so'


# Stock libraries installed under another name of the same length, with their
# SONAME renamed to match (rewrite_dynamic_name); input and output bytes are
# pinned.
# - The hardware-backed Widevine library. The Widevine service opens
#   liboemcrypto.so, which is a device library (media/oemcrypto) that links
#   this one and starts the Widevine trusted app once instead of at every use.
OEMCRYPTO_LIBRARY = 'vendor/lib64/liboemcry_fp.so'
SONAME_REWRITES = {
 OEMCRYPTO_LIBRARY: {
  'from': 'liboemcrypto.so', 'to': 'liboemcry_fp.so',
  'source_sha256': '4efa85060a88764473981f84db3fd5d814f470cc750f4e058a7ec170f8939947',
  'sha256': '248568833323dfb541362725072dd9b004542defeeebd8a90732f00bc927748c',
  'reason': 'Install the stock Widevine library as liboemcry_fp.so, behind the device\'s liboemcrypto.so'},
}


def soname_rewrite(path, original):
    """Apply the reviewed SONAME rewrite of one stock blob; its input and result are pinned."""
    rewrite = SONAME_REWRITES[path]
    if hashlib.sha256(original).hexdigest() != rewrite['source_sha256']:
        raise VendorError('name rewrite input differs from reviewed blob')
    derived = rewrite_dynamic_name(original, SONAME, rewrite['from'], rewrite['to'])
    if hashlib.sha256(derived).hexdigest() != rewrite['sha256']:
        raise VendorError('name rewrite differs from reviewed result')
    return derived


def string_rewrite(path, original):
    """Apply the reviewed string rewrite of one stock blob; its input and result are pinned."""
    rewrite = STRING_REWRITES[path]
    if hashlib.sha256(original).hexdigest() != rewrite['source_sha256']:
        raise VendorError('string rewrite input differs from reviewed blob')
    derived = rewrite_string(original, rewrite['from'], rewrite['to'], rewrite['count'])
    if hashlib.sha256(derived).hexdigest() != rewrite['sha256']:
        raise VendorError('string rewrite differs from reviewed result')
    return derived


def import_redirect(path, original):
    """Apply the reviewed import redirect of one stock blob; its input and result are pinned."""
    redirect = IMPORT_REDIRECTS[path]
    if hashlib.sha256(original).hexdigest() != redirect['source_sha256']:
        raise VendorError('import redirect input differs from reviewed blob')
    derived = redirect_import(original, redirect['from'], redirect['to'])
    if hashlib.sha256(derived).hexdigest() != redirect['sha256']:
        raise VendorError('import redirect differs from reviewed result')
    return derived


def rewrite_string(data, old, new, count):
    """Replace a NUL-terminated string in place, the same length, a pinned number of times.

    Every occurrence of old followed by NUL is replaced; the number must be
    count. None may lie in the dynamic string table, so no symbol, version or
    dependency name changes.
    """
    import struct
    if len(old) != len(new) or data[:5] != b'\x7fELF\x02' or data[5] != 1:
        raise VendorError('unsupported string rewrite')
    shoff, = struct.unpack_from('<Q', data, 0x28)
    shentsize, shnum, _ = struct.unpack_from('<HHH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize) for i in range(shnum)]
    # The string tables the dynamic symbols and the dynamic section use.
    strtabs = [sections[s[6]] for s in sections if s[1] in (6, 11)]
    needle = old.encode() + b'\0'
    found, start = [], data.find(needle)
    while start >= 0:
        found.append(start)
        start = data.find(needle, start + 1)
    if len(found) != count:
        raise VendorError('string to rewrite is not present the reviewed number of times')
    for offset in found:
        if any(t[4] <= offset < t[4] + t[5] for t in strtabs):
            raise VendorError('string to rewrite lies in the dynamic string table')
    out = bytearray(data)
    for offset in found:
        out[offset:offset + len(old)] = new.encode()
    return bytes(out)


def rename_dynamic_symbols(data, pairs):
    """Rename specific undefined dynamic symbols in place; refuse anything unsafe.

    Each new name must have the same length as the old one (so .dynstr offsets
    stay valid). Every old name must resolve to exactly one symbol, that symbol
    must be undefined (so its name is not in the GNU hash table and renaming it
    cannot break symbol lookup for the library's own exports), and the edited
    bytes must belong to no other dynamic symbol's name.
    """
    import struct
    if data[:5] != b'\x7fELF\x02' or data[5] != 1:
        raise VendorError('unsupported ELF for symbol rename')
    shoff, = struct.unpack_from('<Q', data, 0x28)
    shentsize, shnum, _ = struct.unpack_from('<HHH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize) for i in range(shnum)]
    dynsym = [s for s in sections if s[1] == 11]
    if len(dynsym) != 1:
        raise VendorError('unsupported symbol rename')
    dynsym = dynsym[0]
    strtab = sections[dynsym[6]]
    base, size = strtab[4], strtab[5]
    entries = []
    for offset in range(dynsym[4], dynsym[4] + dynsym[5], 24):
        st_name, _, _, shndx, _, _ = struct.unpack_from('<IBBHQQ', data, offset)
        entries.append((st_name, shndx))
    data = bytearray(data)
    edits = []
    for old, new in pairs:
        if len(old) != len(new):
            raise VendorError('symbol rename changes length')
        old_bytes, new_bytes = old.encode(), new.encode()
        matches = [(st_name, shndx) for st_name, shndx in entries
                   if data[base + st_name:base + st_name + len(old_bytes) + 1] == old_bytes + b'\0']
        if len(matches) != 1:
            raise VendorError('symbol to rename is not present exactly once')
        st_name, shndx = matches[0]
        if shndx != 0:
            raise VendorError('symbol to rename is not undefined')
        start = base + st_name
        end = start + len(old_bytes)
        if end >= base + size:
            raise VendorError('symbol name runs past the string table')
        for other_name, _ in entries:
            other = base + other_name
            if other == start:
                continue
            if start < other <= end:
                raise VendorError('symbol name is shared with another symbol')
        edits.append((start, old_bytes, new_bytes))
    for start, old_bytes, new_bytes in edits:
        data[start:start + len(old_bytes)] = new_bytes
    return bytes(data)


def redirect_import(data, old, new):
    """Point one undefined dynamic symbol at another import of the same library, in place.

    The symbol named old takes the name and symbol version of the symbol named
    new, so the relocations that used old resolve to new. Both must be present
    exactly once, undefined, outside the GNU hash table (undefined symbols are
    never hashed) and of the same type and binding. The string table is not
    changed.
    """
    import struct
    if data[:5] != b'\x7fELF\x02' or data[5] != 1:
        raise VendorError('unsupported ELF for import redirect')
    shoff, = struct.unpack_from('<Q', data, 0x28)
    shentsize, shnum, _ = struct.unpack_from('<HHH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize) for i in range(shnum)]
    by_type = {}
    for s in sections:
        by_type.setdefault(s[1], []).append(s)
    dynsym, versym, gnu_hash = by_type.get(11, []), by_type.get(0x6fffffff, []), by_type.get(0x6ffffff6, [])
    if len(dynsym) != 1 or len(versym) != 1 or len(gnu_hash) != 1:
        raise VendorError('unsupported import redirect')
    dynsym, versym, gnu_hash = dynsym[0], versym[0], gnu_hash[0]
    strtab = sections[dynsym[6]]
    base = strtab[4]
    _, symoffset = struct.unpack_from('<II', data, gnu_hash[4])
    symbols = []
    for index, offset in enumerate(range(dynsym[4], dynsym[4] + dynsym[5], 24)):
        st_name, st_info, _, shndx, _, _ = struct.unpack_from('<IBBHQQ', data, offset)
        end = data.index(b'\0', base + st_name)
        symbols.append((index, offset, st_name, st_info, shndx, data[base + st_name:end].decode()))
    found = {}
    for name in (old, new):
        matches = [s for s in symbols if s[5] == name]
        if len(matches) != 1:
            raise VendorError('import to redirect is not present exactly once')
        if matches[0][4] != 0 or matches[0][0] >= symoffset:
            raise VendorError('import to redirect is not an unhashed undefined symbol')
        found[name] = matches[0]
    source, target = found[old], found[new]
    if source[3] != target[3]:
        raise VendorError('imports to redirect differ in type or binding')
    data = bytearray(data)
    struct.pack_into('<I', data, source[1], target[2])
    version = struct.unpack_from('<H', data, versym[4] + 2 * target[0])[0]
    struct.pack_into('<H', data, versym[4] + 2 * source[0], version)
    return bytes(data)


NEEDED, SONAME = 1, 14  # dynamic section tags


def rewrite_needed(data, needed, replacement):
    """Rename one DT_NEEDED string in place; refuse if any other reference shares its bytes."""
    return rewrite_dynamic_name(data, NEEDED, needed, replacement)


def rewrite_dynamic_name(data, entry, needed, replacement):
    """Rename the string of one NEEDED or SONAME entry in place; refuse if any other reference shares its bytes."""
    import struct
    if len(needed) != len(replacement) or data[:5] != b'\x7fELF\x02' or data[5] != 1:
        raise VendorError('unsupported dependency rewrite')
    shoff, = struct.unpack_from('<Q', data, 0x28)
    shentsize, shnum, _ = struct.unpack_from('<HHH', data, 0x3a)
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, shoff + i * shentsize) for i in range(shnum)]
    by_type = {}
    for s in sections:
        by_type.setdefault(s[1], []).append(s)
    dynamic, dynsym = by_type.get(6, []), by_type.get(11, [])
    if len(dynamic) != 1 or len(dynsym) != 1:
        raise VendorError('unsupported dependency rewrite')
    strtab = sections[dynamic[0][6]]
    if strtab is not sections[dynsym[0][6]]:
        raise VendorError('unsupported dependency rewrite')
    base, size = strtab[4], strtab[5]
    references, targets = [], []
    for offset in range(dynamic[0][4], dynamic[0][4] + dynamic[0][5], 16):
        tag, value = struct.unpack_from('<qQ', data, offset)
        if tag in (NEEDED, SONAME, 15, 29):  # and RPATH, RUNPATH
            references.append(value)
            if tag == entry and data[base + value:base + value + len(needed) + 1] == needed.encode() + b'\0':
                targets.append(value)
    for offset in range(dynsym[0][4], dynsym[0][4] + dynsym[0][5], 24):
        references.append(struct.unpack_from('<I', data, offset)[0])
    for kind in (0x6ffffffe, 0x6ffffffd):  # verneed, verdef
        for s in by_type.get(kind, []):
            position = s[4]
            for _ in range(s[7]):
                if kind == 0x6ffffffe:
                    _, count, name, first, following = struct.unpack_from('<HHIII', data, position)
                    references.append(name)
                    item = position + first
                    for _ in range(count):
                        _, _, _, name, step = struct.unpack_from('<IHHII', data, item)
                        references.append(name)
                        item += step
                else:
                    _, _, _, count, _, first, following = struct.unpack_from('<HHHHIII', data, position)
                    item = position + first
                    for _ in range(count):
                        name, step = struct.unpack_from('<II', data, item)
                        references.append(name)
                        item += step
                position += following
    if len(targets) != 1:
        raise VendorError('dependency to rewrite is not present exactly once')
    start = targets[0]
    end = start + len(needed)
    if end >= size or any(start < r <= end for r in references) or references.count(start) != 1:
        raise VendorError('dependency string is shared with another reference')
    return data[:base + start] + replacement.encode() + data[base + end:]


def needed_rewrite(path, original):
    """Apply the reviewed dependency rewrite of one stock blob; its input and result are pinned."""
    rewrite = NEEDED_REWRITES[path]
    if hashlib.sha256(original).hexdigest() != rewrite['source_sha256']:
        raise VendorError('dependency rewrite input differs from reviewed blob')
    derived = original
    if 'symbols' in rewrite:
        derived = rename_dynamic_symbols(derived, SYMBOL_RENAMES[rewrite['symbols']])
    derived = rewrite_needed(derived, rewrite['needed'], rewrite['replacement'])
    if hashlib.sha256(derived).hexdigest() != rewrite['sha256']:
        raise VendorError('dependency rewrite differs from reviewed result')
    return derived


def reachable(selection):
    """Keep explicit static/dynamic roots and their transitive ELF and dlopen providers."""
    paths = {r['path'] for r in selection['files']}
    roots = selection['roots']
    if not roots or len(roots) != len(set(roots)) or not set(roots) <= paths:
        raise VendorError('invalid native runtime roots')
    kept, pending = set(), list(roots)
    while pending:
        path = pending.pop()
        if path in kept:
            continue
        kept.add(path)
        pending.extend(e['provider'] for e in selection['edges']
                       if e['consumer'] == path and e['kind'] in ('selected-stock', RUNTIME_EDGE))
    if not kept <= paths:
        raise VendorError('runtime dependency has no selected provider')
    return kept


def render(recipe, selection, notice_kind):
    """Bind every ELF and dependency to the selected recipe before rendering."""
    if not re.fullmatch(r'[A-Za-z0-9_]+', notice_kind):
        raise VendorError('invalid Android notice classification')
    rows = {r['path']: r for r in recipe['files']}
    elfs = {r['path']: r for r in selection['files']}
    if len(elfs) != len(selection['files']) or not elfs:
        raise VendorError('empty or duplicate ELF selection')
    for path, row in elfs.items():
        if path not in rows or any(row[k] != rows[path][k] for k in ('sha256', 'bytes')):
            raise VendorError('ELF selection identity differs from stock recipe')
        if not path.startswith(('vendor/lib64/', 'vendor/bin/')):
            raise VendorError('unsupported native install partition')
    dependencies = {path: [] for path in elfs}
    # dlopen providers are installed with their consumer but never linked.
    required = {path: [] for path in elfs}
    edge_keys = set()
    for edge in selection['edges']:
        if edge['consumer'] not in elfs:
            raise VendorError('undeclared ELF consumer')
        key = (edge['consumer'], edge['needed'])
        if key in edge_keys:
            raise VendorError('duplicate or ambiguous ELF dependency')
        edge_keys.add(key)
        if edge['kind'] == 'selected-stock':
            provider = edge['provider']
            if provider not in elfs or provider not in rows[edge['consumer']]['dependencies']:
                raise VendorError('undeclared ELF dependency')
            stem = Path(provider).name.removesuffix('.so')
            dep = stem if stem in SOURCE_INTERFACES else module(provider)
        elif edge['kind'] == RUNTIME_EDGE:
            provider = edge['provider']
            declared = {r['path']: r['soname'] for r in rows[edge['consumer']].get('runtime_dependencies', [])}
            if (provider not in elfs or declared.get(provider) != edge['needed']
                    or Path(provider).name != edge['needed']):
                raise VendorError('undeclared runtime dependency')
            stem = Path(provider).name.removesuffix('.so')
            required[edge['consumer']].append(stem if stem in SOURCE_INTERFACES else module(provider))
            continue
        elif edge['kind'] == 'platform-or-vndk34':
            if not re.fullmatch(r'[A-Za-z0-9_.@+-]+\.so', edge['needed']):
                raise VendorError('invalid platform dependency')
            if not edge['export_lists'] or any(p not in {
                    '/etc/llndk.libraries.34.txt', '/etc/vndkcore.libraries.34.txt',
                    '/etc/vndksp.libraries.34.txt', '/etc/vndkprivate.libraries.34.txt'}
                    for p in edge['export_lists']):
                raise VendorError('unreviewed platform export namespace')
            # The export lists record the stock VNDK 34 interface a blob was
            # built against. The vendor is an Android 17 vendor without a VNDK
            # version, so the dependency is the current vendor variant.
            dep = edge['needed'].removesuffix('.so')
            rewrite = NEEDED_REWRITES.get(edge['consumer'])
            if rewrite and rewrite['needed'] == edge['needed']:
                if rewrite.get('keep_link'):
                    # The blob imports the original library's other symbols
                    # and reaches them through the replacement, which links
                    # it. Soong's ELF check resolves imports only against the
                    # listed shared_libs, so both are listed; the blob's
                    # DT_NEEDED names only the replacement.
                    dependencies[edge['consumer']].append(dep)
                dep = rewrite['module']
        elif edge['kind'] == 'source-module':
            dep = edge['needed'].removesuffix('.so')
            if dep not in SOURCE_MODULE_DEPENDENCIES or edge['needed'] != dep + '.so':
                raise VendorError('unreviewed source module dependency')
            rewrite = NEEDED_REWRITES.get(edge['consumer'])
            if rewrite and rewrite['needed'] == edge['needed']:
                # As for platform libraries above (the codec service's minijail
                # library is a source module).
                if rewrite.get('keep_link'):
                    dependencies[edge['consumer']].append(dep)
                dep = rewrite['module']
        else:
            raise VendorError('unresolved ELF dependency')
        dependencies[edge['consumer']].append(dep)
    for path in elfs:
        declared = set(rows[path]['dependencies'])
        observed = {e['provider'] for e in selection['edges']
                    if e['consumer'] == path and e['kind'] == 'selected-stock'}
        if declared != observed:
            raise VendorError('incomplete selected ELF dependency edges')
        declared_runtime = {r['path'] for r in rows[path].get('runtime_dependencies', [])}
        observed_runtime = {e['provider'] for e in selection['edges']
                            if e['consumer'] == path and e['kind'] == RUNTIME_EDGE}
        if declared_runtime != observed_runtime:
            raise VendorError('incomplete selected runtime dependency edges')
    firmware = selection.get('firmware_inputs', [])
    firmware_paths = {r['path'] for r in firmware}
    if len(firmware_paths) != len(firmware):
        raise VendorError('duplicate firmware input')
    for item in firmware:
        path = item['path']
        if (not path.startswith('vendor/firmware/') or path not in rows
                or rows[path]['component_id'] != 'firmware-trusted-boot'
                or any(rows[path][k] != item[k] for k in ('sha256', 'bytes'))
                or not item.get('consumer') or not item.get('source')):
            raise VendorError('missing or inconsistent firmware dependency')
    text = '// Generated from the selected stock recipe; do not edit.\n'
    text += blueprint('package', {'default_applicable_licenses': ['fp6_selected_stock_notices']})
    text += blueprint('license', {'name': 'fp6_selected_stock_notices',
                                 'license_kinds': [notice_kind], 'license_text': ['NOTICE.xml']})
    for partition in sorted({p.split('/')[0] for p in rows} - {'vendor'}):
        if partition not in PARTITIONS:
            raise VendorError('unsupported install partition')
        text += blueprint('license', {'name': notice_license(partition), 'license_kinds': [notice_kind],
                                     'license_text': ['NOTICE-' + partition + '.xml']})
    kept = reachable(selection)
    names, consumed = [], set(elfs) - kept
    runtime_only = set()
    for path in sorted(elfs):
        if path not in kept:
            continue
        stem = Path(path).name.removesuffix('.so')
        if stem in SOURCE_INTERFACES:
            consumed.add(path)
            continue
        name = module(path)
        names.append(name)
        consumed.add(path)
        library = path.endswith('.so')
        base = Path('vendor/lib64' if library else 'vendor/bin')
        relative = Path(path).parent.relative_to(base).as_posix()
        props = {'name': name, 'vendor': True, 'compile_multilib': '64',
                 'srcs': ['files/' + path], 'stem': stem, 'strip': {'none': True},
                 'shared_libs': sorted(set(dependencies[path])), 'system_shared_libs': []}
        if library and stem in ODM_LIBRARIES:
            if relative != '.':
                raise VendorError('odm library outside lib64')
            del props['vendor']
            props = {'name': name, 'device_specific': True, **{k: v for k, v in props.items() if k != 'name'}}
        dropped = RUNTIME_ONLY_AIDL.intersection(props['shared_libs'])
        if dropped:
            props['shared_libs'] = [d for d in props['shared_libs'] if d not in dropped]
            props['check_elf_files'] = False
            runtime_only.update(dropped)
        if path in VERSIONED_LLNDK_IMPORTS or path == OPENCL_RUNTIME:
            props['check_elf_files'] = False
        if required[path]:
            props['required'] = sorted(set(required[path]))
        if relative != '.':
            props['relative_install_path'] = relative
        if library and stem in LIBRARY_VINTF:
            config = 'vendor/etc/vintf/manifest/' + LIBRARY_VINTF[stem]
            if config not in rows:
                raise VendorError('missing library VINTF declaration')
            props['vintf_fragments'] = ['files/' + config]
            consumed.add(config)
        if not library:
            if stem not in ACTIVATION:
                raise VendorError('native executable lacks reviewed activation')
            rc, fragment = ACTIVATION[stem]
            for key, directory, filenames in [('init_rc', 'init', rc),
                                               ('vintf_fragments', 'vintf/manifest', fragment)]:
                filenames = (filenames,) if isinstance(filenames, str) else (filenames or ())
                for filename in filenames:
                    config = 'vendor/etc/' + directory + '/' + filename
                    if config not in rows:
                        raise VendorError('missing service activation file')
                    props.setdefault(key, []).append('files/' + config)
                    consumed.add(config)
        text += blueprint('cc_prebuilt_library_shared' if library else 'cc_prebuilt_binary', props)
    for path in sorted(rows):
        partition = path.split('/')[0]
        if partition == 'vendor' and path not in STOCK_APPS and path not in STOCK_APEXES:
            continue
        flag = 'vendor' if partition == 'vendor' else PARTITIONS[partition][0]
        if path == carrier_data.APK_PATH:
            consumed.add(path)
            text += blueprint('filegroup', {
                'name': 'fp6_stock_carrier_assets',
                'srcs': [carrier_data.ASSET_DIRECTORY + '/*.xml'],
                'path': 'carrier-assets', 'licenses': [notice_license(partition)]})
        elif path in STOCK_APPS:
            name, privileged = STOCK_APPS[path]
            if Path(path).parent.name != name:
                raise VendorError('stock app install directory differs')
            names.append(name)
            consumed.add(path)
            text += blueprint('android_app_import', {
                'name': name, flag: True, 'apk': 'files/' + path, 'presigned': True,
                'preprocessed': True, 'privileged': privileged, 'dex_preopt': {'enabled': False},
                'enforce_uses_libs': False, 'licenses': [notice_license(partition)]})
        elif path in STOCK_APEXES:
            apex = STOCK_APEXES[path]
            if (Path(path).parent.as_posix() != 'vendor/apex' or Path(path).suffix != '.apex'
                    or any(rows[path][k] != apex[k] for k in ('sha256', 'bytes', 'metadata'))):
                raise VendorError('stock APEX differs from its reviewed identity')
            names.append(apex['name'])
            consumed.add(path)
            # A plain src, not one per architecture: the image tools are built
            # for a generic x86_64 target in the same source tree, and Soong
            # refuses a prebuilt_apex that has no source for the target's
            # architecture. Only this product's package list installs it.
            text += blueprint('prebuilt_apex', {
                'name': apex['name'], 'src': 'files/' + path, 'filename': Path(path).name,
                'soc_specific': True, 'licenses': [notice_license(partition)]})
        elif path in STOCK_JNI:
            if rows[path]['dependencies'] or partition not in ('system_ext', 'product'):
                raise VendorError('stock JNI library has unreviewed dependencies')
            name = module(path)
            names.append(name)
            consumed.add(path)
            jni = {'name': name, flag: True, 'compile_multilib': '64', 'srcs': ['files/' + path],
                   'stem': Path(path).name.removesuffix('.so'), 'strip': {'none': True},
                   'shared_libs': STOCK_JNI[path], 'system_shared_libs': [],
                   'licenses': [notice_license(partition)]}
            text += blueprint('cc_prebuilt_library_shared', jni)
        elif path not in STOCK_DATA or (path in STOCK_LIBRARIES and STOCK_LIBRARIES[path] not in rows):
            raise VendorError('unclassified Android installation input')
    for link in recipe.get('symlinks', []):
        destination = vendor_files.link_destination(link)
        partition = link['path'].split('/')[0]
        if partition == 'vendor':
            if destination not in elfs:
                raise VendorError('alias has no native provider')
            placement = {'vendor': True}
        else:
            if destination not in STOCK_JNI or destination not in rows or not link['path'].startswith(tuple(
                    str(Path(app).parent) + '/lib/arm64/' for app in STOCK_APPS)):
                raise VendorError('alias has no native provider')
            placement = {PARTITIONS[partition][0]: True, 'licenses': [notice_license(partition)]}
        name = module(link['path']) + '_alias'
        names.append(name)
        text += blueprint('install_symlink', dict(name=name, **placement,
                          installed_location=link['path'].removeprefix(partition + '/'),
                          symlink_target=link['target'], required=[module(destination)]))
    dsp_names = set()
    for path in sorted(rows):
        if not path.startswith(DSP_DIRECTORIES):
            continue
        if (path in elfs or Path(path).parent.as_posix() + '/' not in DSP_DIRECTORIES
                or not re.fullmatch(r'[A-Za-z0-9_]+\.so', Path(path).name) or Path(path).name in dsp_names):
            raise VendorError('invalid DSP library input')
        dsp_names.add(Path(path).name)
        name = module(path)
        names.append(name)
        consumed.add(path)
        text += blueprint('prebuilt_rfsa', {'name': name, 'vendor': True, 'src': 'files/' + path,
                                            'filename': Path(path).name, 'relative_install_path': 'adsp'})
    make = '# Generated from the authenticated selection.\nPRODUCT_PACKAGES += ' + ' '.join(names)
    if runtime_only:
        make += '\nPRODUCT_PACKAGES += ' + ' '.join(sorted(d + '.vendor' for d in runtime_only))
    make += '\nPRODUCT_VENDOR_PROPERTIES += ro.hardware.egl=adreno ro.hardware.vulkan=adreno\n'
    for path in sorted(set(rows) - consumed):
        partition = path.split('/')[0]
        if partition in PARTITIONS and path in STOCK_DATA:
            make += ('PRODUCT_COPY_FILES += vendor/fairphone/FP6/files/' + path + ':'
                     + PARTITIONS[partition][1] + '/' + path.removeprefix(partition + '/') + '\n')
            continue
        if path in elfs or path.startswith(('vendor/etc/init/', 'vendor/etc/vintf/')) or (
                path not in firmware_paths and not path.startswith('vendor/etc/')
                and not any(p.fullmatch(path) for p in LIB64_DATA)):
            raise VendorError('unclassified Android installation input')
        make += 'PRODUCT_COPY_FILES += vendor/fairphone/FP6/files/' + path + ':$(TARGET_COPY_OUT_VENDOR)/' + path.removeprefix('vendor/') + '\n'
    # Derived files with no stock row of their own (generate() writes them).
    for path, rule in sorted(MEDIA_HWDEC_COPIES.items()):
        if rule['from'] not in rows or path in rows:
            raise VendorError('hardware decoding configuration has no selected stock input')
        make += 'PRODUCT_COPY_FILES += vendor/fairphone/FP6/files/' + path + ':$(TARGET_COPY_OUT_VENDOR)/' + path.removeprefix('vendor/') + '\n'
    return {'Android.bp': text.encode(), 'device-vendor.mk': make.encode(), 'modules.json': encoded(names)}


# The vendor patch level is the one the selected stock vendor files were
# released with: ro.vendor.build.security_patch of the stock vendor/build.prop,
# which the recipe pins by hash under build_properties.
VENDOR_BUILD_PROP = 'vendor/build.prop'
VENDOR_PATCH_PROPERTY = 'ro.vendor.build.security_patch'


def iso_date(value, what):
    """A real calendar date written as YYYY-MM-DD."""
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise VendorError(what + ' is not a YYYY-MM-DD date')
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise VendorError(what + ' is not a real date') from None


def vendor_patch_level(data, release_date=None, today=None):
    """The patch level the stock vendor build.prop sets, checked strictly.

    The property must be set exactly once to a real date. Stock builds are made
    before the bulletin date they carry (a build of 31 August can carry a
    5 September patch level), so the bound is the factory package's release
    date and today, not the build date.
    """
    values = []
    for line in data.decode('latin-1').splitlines():
        key, separator, value = line.partition('=')
        if separator and not line.lstrip().startswith('#') and key.strip() == VENDOR_PATCH_PROPERTY:
            values.append(value.strip())
    if len(values) != 1:
        raise VendorError('the stock vendor build.prop must set ' + VENDOR_PATCH_PROPERTY + ' exactly once')
    patch = iso_date(values[0], 'the stock vendor patch level')
    if release_date is not None and patch > iso_date(release_date, 'the factory package release date'):
        raise VendorError(f'the stock vendor patch level {patch} is later than the factory package release date')
    if patch > (today or datetime.datetime.now(datetime.timezone.utc).date()):
        raise VendorError(f'the stock vendor patch level {patch} is in the future')
    return patch.isoformat()


def stock_vendor_patch_level(recipe, inputs, scratch, release_date=None, today=None):
    """Authenticate the pinned stock vendor build.prop and read its patch level."""
    rows = [r for r in recipe.get('build_properties', []) if r['input'] == VENDOR_BUILD_PROP]
    if len(rows) != 1:
        raise VendorError('the selected-file recipe does not pin the stock vendor build.prop')
    copy = Path(scratch) / 'stock-vendor-build.prop'
    vendor_files.copy_verified(inputs, rows[0], copy)
    return vendor_patch_level(copy.read_bytes(), release_date, today)


def board_config(patch):
    return ('# ' + VENDOR_PATCH_PROPERTY + ' of the stock vendor image (' + VENDOR_BUILD_PROP + ').\n'
            'VENDOR_SECURITY_PATCH := ' + patch + '\n').encode()


# The firmware release table (firmware_release.py) sits at the tree root, next
# to the build files, and device-vendor.mk installs it for fwrelease.
FIRMWARE_TABLE = 'firmware-releases.txt'


RADIO_DIRECTORY = 'radio'


def update_firmware_list(partitions):
    """The device-vendor.mk lines that name the A/B firmware in every update."""
    if not partitions or not all(re.fullmatch(r'[a-z0-9][a-z0-9_-]*', p) for p in partitions):
        raise VendorError('invalid update firmware partition')
    return ('AB_OTA_PARTITIONS += \\\n'
            + ' \\\n'.join('    ' + p for p in partitions) + '\n').encode()


def update_firmware_makefile(partitions):
    """Android.mk: the build copies each image into the update inputs (RADIO/)."""
    lines = ['# Generated by diamaneos-tools from the stock factory package. Do not edit.',
             'LOCAL_PATH := $(call my-dir)', '', 'ifeq ($(TARGET_DEVICE),FP6)']
    lines += [f'$(call add-radio-file,{RADIO_DIRECTORY}/{p}.img)' for p in partitions]
    return ('\n'.join(lines + ['endif']) + '\n').encode()


def stage_update_firmware(factory_zip, inventory, firmware_plan, update_firmware, scratch, directory):
    """Copy the update's firmware images out of the factory package as <partition>.img.

    firmware.stage checks the package and each image against the inventory."""
    images = sorted(set(update_firmware.values()))
    if len(images) != len(update_firmware):
        raise VendorError('two update partitions share one firmware image')
    scratch.mkdir()
    directory.mkdir()
    firmware.stage(factory_zip, inventory,
                   dict(firmware_plan, images={n: firmware_plan['images'][n] for n in images}), scratch)
    for partition, image in update_firmware.items():
        (scratch / image).rename(directory / (partition + '.img'))


def firmware_table_copy():
    return ('PRODUCT_COPY_FILES += vendor/fairphone/FP6/' + FIRMWARE_TABLE + ':$(TARGET_COPY_OUT_VENDOR)/'
            + firmware_release.TABLE_PATH.removeprefix('vendor/') + '\n').encode()


# The Fairphone Camera (com.fps.camera) is not installed here: the App Store
# installs it. It loads the stock camera libraries and calls the stock algorithm
# service selected here, so the APK that fits this tree is the one the same
# stock release ships. The recipe pins that APK by size and SHA-256 under
# catalog_apps. Extraction reads it out of the stock system image and checks
# it, generation checks it again, and nothing installs it.
# The vendor image declares a system feature named after the first 16 hex
# characters of that SHA-256, next to the device's own
# de.diamaneos.fairphone_camera. A catalog version of the app lists the feature
# of its own APK, and the App Store offers a version only where every feature
# it lists is declared. Stock releases that ship the same APK give the same
# name. The file sits at the tree root, and device-vendor.mk installs it.
# The row may also list, under also_offered, the APKs of earlier stock
# releases that work with this release's files. Their features are declared
# too, so a catalog version that is still current, or that Android cannot
# downgrade, stays offered after a stock move.
CAMERA_SERVICE = 'vendor/bin/hw/cameraalgoservice'
CAMERA_APK = 'system/system/priv-app/FPCamera/FPCamera.apk'
CAMERA_APK_FEATURE = 'de.diamaneos.fairphone_camera.apk_'
# Not named *.apk.xml: nothing that looks for APKs by name should ever stop at it.
CAMERA_APK_FEATURE_FILE = 'de.diamaneos.fairphone_camera.app.xml'
FEATURE_HASH_CHARACTERS = 16


def catalog_app_feature(recipe, app, prefix):
    """The feature of a stock app the recipe pins under catalog_apps: the prefix and the start
    of the APK's SHA-256. None when the recipe does not pin the app."""
    rows = [r for r in recipe.get('catalog_apps', []) if r['input'] == app]
    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0].get('sha256'), str) \
            or not re.fullmatch(r'[a-f0-9]{64}', rows[0]['sha256']):
        raise VendorError('the selected-file recipe does not pin one valid ' + Path(app).name)
    return prefix + rows[0]['sha256'][:FEATURE_HASH_CHARACTERS]


def catalog_app_features(recipe, app, prefix):
    """The app's own feature (catalog_app_feature) first, then the feature of each earlier APK the row
    lists under also_offered, in order. None when the recipe does not pin the app."""
    own = catalog_app_feature(recipe, app, prefix)
    if own is None:
        return None
    row, = [r for r in recipe['catalog_apps'] if r['input'] == app]
    features = [own]
    for earlier in row.get('also_offered', []):
        if set(earlier) != {'sha256', 'version_code', 'stock_build'} \
                or not isinstance(earlier['sha256'], str) or not re.fullmatch(r'[a-f0-9]{64}', earlier['sha256']) \
                or type(earlier['version_code']) is not int or earlier['version_code'] <= 0 \
                or not isinstance(earlier['stock_build'], str) or not earlier['stock_build'] \
                or earlier['stock_build'] == recipe.get('stock_build'):
            raise VendorError('the selected-file recipe lists an invalid earlier ' + Path(app).name)
        feature = prefix + earlier['sha256'][:FEATURE_HASH_CHARACTERS]
        if feature in features:
            raise VendorError('the selected-file recipe lists the same ' + Path(app).name + ' twice')
        features.append(feature)
    return features


def camera_apk_features(recipe):
    """The features of the stock camera APK and of the earlier ones also offered (catalog_app_features).
    None when the recipe pins no camera APK."""
    camera_apk_feature(recipe)
    return catalog_app_features(recipe, CAMERA_APK, CAMERA_APK_FEATURE)


def camera_apk_feature(recipe):
    """de.diamaneos.fairphone_camera.apk_ae8ebfd8191c2946 for the stock camera APK whose SHA-256
    starts with ae8ebfd8191c2946. None when the recipe pins no camera APK."""
    feature = catalog_app_feature(recipe, CAMERA_APK, CAMERA_APK_FEATURE)
    if feature and not any(row['path'] == CAMERA_SERVICE for row in recipe['files']):
        raise VendorError('the stock camera APK is pinned without the algorithm service it calls')
    return feature


def camera_apk_feature_file(features):
    if isinstance(features, str):
        features = [features]
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!-- Generated by diamaneos-tools from the SHA-256 of the stock camera APK. Do not edit. -->\n'
            '<permissions>\n'
            + ''.join('    <feature name="' + feature + '" />\n' for feature in features)
            + '</permissions>\n').encode()


def camera_apk_feature_copy():
    return ('PRODUCT_COPY_FILES += vendor/fairphone/FP6/' + CAMERA_APK_FEATURE_FILE
            + ':$(TARGET_COPY_OUT_VENDOR)/etc/permissions/' + CAMERA_APK_FEATURE_FILE + '\n').encode()


def add_camera_apk_feature(rendered, recipe):
    """Add the camera APK features to a rendered tree and return their names, the stock APK's
    first (None without a camera APK)."""
    features = camera_apk_features(recipe)
    if features:
        rendered[CAMERA_APK_FEATURE_FILE] = camera_apk_feature_file(features)
        rendered['device-vendor.mk'] += camera_apk_feature_copy()
    return features


# Not selected: the stock audio_effects.xml and its four Qualcomm effect
# libraries. The device installs its own effects configuration (AOSP software
# effects, no DSP offload halves) and builds the VoIP pre-processing
# descriptors and volume listener from source (device audio/effects).
AUDIO_CONFIG_REWRITES = {
    'vendor/etc/audio/sku_volcano/resourcemanager_volcano_mtp_fps.xml': {
        'source_sha256': 'ad423c0311b365759c692c64bc5f25ddca7ee788e8b769f2d53f8e801d4e3513',
        'sha256': 'e507aa16508f03f8550b49e11ec7440bf32b68e1c29648a28bd27bd3f00d0f5e',
        'reason': 'Disable context detection and remove deferred sound-trigger/model configuration'},
    'vendor/etc/audio/sku_volcano/audio_policy_configuration.xml': {
        'source_sha256': '93d04bc932eedd93062169d6bc098e04c3336993fe7b14dd83f5d2bdbdae7b49',
        'sha256': 'cb1cd057830e8ef17f98e7d2b208a15c4622917c930316b2be93e1b6014d1239',
        'reason': 'Route Bluetooth A2DP and LE audio through the AOSP software Bluetooth audio module instead of DSP '
                  'offload, decode compressed music in the sandboxed software codecs instead of the DSP, and play '
                  'USB audio devices and headsets through the AOSP USB audio module instead of DSP offload'},
}
# Primary-module device ports that exist only for Bluetooth DSP offload.
BT_OFFLOAD_PORTS = (b'BT A2DP Out', b'BT A2DP Headphones', b'BT A2DP Speaker', b'BT BLE Out',
                    b'BT BLE Speaker', b'BT BLE Broadcast', b'A2DP In', b'BLE In')


def bluetooth_software_audio_policy(data):
    """Drop the offload-only Bluetooth ports and compressed offload; use the AOSP Bluetooth module."""
    names = b'|'.join(re.escape(n) for n in BT_OFFLOAD_PORTS)
    derived = re.sub(rb'^[ \t]*<devicePort tagName="(?:' + names + rb')"[^>]*>.*?</devicePort>\n',
                     b'', data, flags=re.S | re.M)
    derived = re.sub(rb'^[ \t]*<route type="mix" sink="(?:' + names + rb')"\s+sources="[^"]*"/>\n',
                     b'', derived, flags=re.M)
    derived = re.sub(rb'sources="([^"]*)"', lambda m: b'sources="' + b','.join(
        s for s in m[1].split(b',') if s not in (b'A2DP In', b'BLE In')) + b'"', derived)
    # No compressed offload: apps cannot hand MP3, AAC, FLAC and other bitstreams to the
    # closed DSP decoders; Android's sandboxed software codecs decode them instead.
    derived = re.sub(rb'^[ \t]*<mixPort name="compressed_offload".*?</mixPort>\n', b'', derived, flags=re.S | re.M)
    derived = derived.replace(b',compressed_offload', b'')
    return derived.replace(
        b'        <!-- Bluetooth Audio HAL for hearing aid -->\n'
        b'        <xi:include href="/vendor/etc/bluetooth_qti_hearing_aid_audio_policy_configuration.xml"/>\n',
        b'        <!-- Bluetooth Audio HAL: AOSP software A2DP, hearing aid and LE audio -->\n'
        b'        <xi:include href="/vendor/etc/bluetooth_with_le_audio_policy_configuration_7_0.xml"/>\n')


# Primary-module ports for Qualcomm's USB audio offload, whose kernel driver the
# FP6 does not ship, and the mix ports that only reach them.
USB_OFFLOAD_PORTS = (b'USB Device Out', b'USB Headset Out', b'USB Device In', b'USB Headset In')
USB_OFFLOAD_MIXES = (b'hifi_playback', b'usb_surround_sound', b'hifi_input')


def usb_generic_audio_policy(data):
    """Move USB devices and headsets from the primary module to the AOSP USB module."""
    names = b'|'.join(re.escape(n) for n in USB_OFFLOAD_PORTS + USB_OFFLOAD_MIXES)
    derived = re.sub(rb'^[ \t]*<devicePort tagName="(?:' + names + rb')"[^>]*>.*?</devicePort>\n',
                     b'', data, flags=re.S | re.M)
    derived = re.sub(rb'^[ \t]*<mixPort name="(?:' + names + rb')"[^>]*?(?:/>|>.*?</mixPort>)\n',
                     b'', derived, flags=re.S | re.M)
    derived = re.sub(rb'^[ \t]*<route type="mix" sink="(?:' + names + rb')"\s+sources="[^"]*"\s*/>\n',
                     b'', derived, flags=re.M)
    derived = re.sub(rb'sources="([^"]*)"', lambda m: b'sources="' + b','.join(
        s for s in m[1].split(b',') if s not in USB_OFFLOAD_PORTS) + b'"', derived)
    return re.sub(rb'^        <!-- Usb Audio HAL -->\n        <module name="usb" halVersion="2.0">\n.*?\n        </module>\n',
                  b'        <!-- USB Audio HAL: AOSP USB devices, headsets and accessories -->\n'
                  b'        <xi:include href="/vendor/etc/usb_audio_policy_configuration.xml"/>\n',
                  derived, flags=re.S | re.M)


def audio_config(path, data):
    """Pinned removal of sound-trigger, Bluetooth and USB offload configuration."""
    rule = AUDIO_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('audio configuration differs from reviewed EU stock input')
    if path.endswith('/audio_policy_configuration.xml'):
        derived = usb_generic_audio_policy(bluetooth_software_audio_policy(data))
    else:
        derived = data.replace(b'<param key="context_manager_enable" value ="true" />',
                               b'<param key="context_manager_enable" value ="false" />')
        derived = re.sub(rb'    <sound_trigger_platform_info>.*?</sound_trigger_platform_info>\n',
                         b'', derived, flags=re.S)
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived audio configuration differs from reviewed result')
    return derived


CAMERA_CONFIG_REWRITES = {
    'vendor/etc/init/vendor.qti.camera.provider-service_64.rc': {
        'source_sha256': 'ccc0c2b945c1be4fee8061ddc519d090c2c8f76ea70b3c733b11429eb20175f8',
        'sha256': 'da955f72ded8e2d93776745149958b7f421c158ce54365330e629828af6e496d',
        'reason': 'Limit camera provider groups to camera, media (secure FastRPC node), oem_2907 (thermal) '
                  'and wakelock; drop the undeclared offline camera, postproc and AON interface lines and the '
                  'cam_event_inject fault-injection chown; add class cameraWatchdog so init restarts the '
                  'provider with cameraserver'},
    'vendor/etc/camera/camxoverridesettings.txt': {
        'source_sha256': '000b95e0c922c63cbc0f5466178cad054c99916ec1f4b1dcf66a90f9e564a694',
        'sha256': '3cbd02a4d24994f05dbf0bf92fffb7f3b32b50fb5d2de75ec43b2585b332060e',
        'reason': 'Turn off CamX camera core dumps (text, binary and their offline logging): they keep '
                  'camera state, metadata and logs in /data/vendor/camera/coredump, and writing one after '
                  'a recovery can hang the provider'},
}

CAMX_NO_CORE_DUMPS = (
    b'\n# DiamaneOS: no camera core dumps. They hold camera state, metadata and logs in\n'
    b'# /data/vendor/camera/coredump, and writing one after a recovery can hang the provider.\n'
    b'enableCameraCoreDumpText=FALSE\n'
    b'enableCameraCoreDumpBinary=FALSE\n'
    b'enableCoredumpOfflineTextLogging=FALSE\n'
    b'enableCoredumpOfflineBinaryLogging=FALSE\n')


def camera_config(path, data):
    """Pinned reductions of the stock camera provider service definition and CamX overrides."""
    rule = CAMERA_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('camera configuration differs from reviewed EU stock input')
    if path.endswith('/camxoverridesettings.txt'):
        derived = data + CAMX_NO_CORE_DUMPS
    else:
        derived = camera_provider_rc(data)
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived camera configuration differs from reviewed result')
    return derived


def camera_provider_rc(data):
    # The offline camera service is not declared (LIBRARY_VINTF), so the
    # provider does not advertise it either.
    derived = re.sub(rb'^    interface aidl vendor\.qti\.hardware\.camera\.offlinecamera\.IOfflineCameraService/default\n',
                     b'', data, flags=re.M)
    derived = re.sub(rb'^    interface vendor\.qti\.hardware\.camera\.(?:postproc|aon)@1\.0::\S+ \S+\n',
                     b'', derived, flags=re.M)
    derived = derived.replace(b'    group audio camera input drmrpc oem_2907 oem_2912 wakelock\n',
                              b'    group camera media oem_2907 wakelock\n')
    # cameraserver.rc restarts class cameraWatchdog with cameraserver, so a provider left with a
    # hung session (CamX close() that never returns) restarts with it, as AOSP intends.
    derived = derived.replace(b'    class hal\n', b'    class hal cameraWatchdog\n')
    return re.sub(rb'\non boot\n    chown cameraserver camera /sys/module/camera/parameters/cam_event_inject\n\Z',
                  b'', derived)


TELEPHONY_CONFIG_REWRITES = {
    'vendor/etc/init/qcrilNrd.rc': {
        'source_sha256': 'fbb2c179c4c4ede0ceb3445dbb7c169f198546f4d1eed672d2ff8287eb74e26a',
        'sha256': 'd41b734e8a936f052de2fbddd44ab9a441f1b9ff32f9ba6a5c8c47864edaf66f',
        'reason': 'Drop the log, readproc, diag (oem_2901) and SSG socket (oem_2912) groups from the radio daemon'},
    'vendor/etc/qcril_database/qcrilNr.db': {
        'source_sha256': '02fe923c48da86a583c5017bc93f97fbcf05198d56ebf15626c014f84402d82c',
        'sha256': '355131cac7371611eb3518c03cff0e6728825e9be5f13e5d45f75bd27c652885',
        'reason': 'Turn off QCRIL power-up optimisation, which holds incoming SMS and USSD until an OEM-hook '
                  'UI-ready call we do not ship, and bump the version so an existing /data copy is upgraded'},
}


def telephony_config(path, data):
    """Pinned reductions of the stock radio daemon and QCRIL database."""
    rule = TELEPHONY_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('telephony configuration differs from reviewed EU stock input')
    if path.endswith('/qcrilNrd.rc'):
        derived = data.replace(b'    group radio cache inet misc audio log readproc wakelock oem_2901 oem_2912\n',
                               b'    group radio cache inet misc audio wakelock\n')
    else:
        # Same-length edits of two SQLite records (SQLite keeps no page
        # checksums): poweron_opt def_val 1 -> 0 and qcrildb_version 15.0 -> 16.0.
        derived = (data.replace(b'\x04M\x0f\x00persist.vendor.radio.poweron_opt1',
                                b'\x04M\x0f\x00persist.vendor.radio.poweron_opt0')
                       .replace(b'\x04+\x15\x00qcrildb_version15.0', b'\x04+\x15\x00qcrildb_version16.0'))
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived telephony configuration differs from reviewed result')
    return derived


TEE_SERVICE_REWRITES = {
    'vendor/etc/init/qseecomd.rc': {
        'source_sha256': '072f7b6cb8c88d556296b1b603cc3a2573d5064e26cab6b0e35a12d25f692d45',
        'sha256': '5c6b70c4390ead3eb0f9b8875bad7704cc47d42f6e575d34d393d94ba1038a74',
        'reason': 'Keep qseecomd until the other services have ended at a shutdown (shutdown critical). It does '
                  'the file and RPMB writes of the trusted apps and exits at once on SIGTERM, which could cut a '
                  'sequence of writes in the middle'},
}


def tee_service(path, data):
    """Pinned addition to the stock service definition of qseecomd, whose lines end the file."""
    rule = TEE_SERVICE_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('TEE service definition differs from reviewed EU stock input')
    derived = data + b'    shutdown critical\n'
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived TEE service definition differs from reviewed result')
    return derived


def stock_library_declaration(path, data):
    """A selected stock permission XML may only declare its reviewed shared library."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise VendorError('stock permission file is not well formed') from None
    children = list(root)
    if (root.tag != 'permissions' or root.attrib or len(children) != 1 or children[0].tag != 'library'
            or set(children[0].attrib) != {'name', 'file'} or list(children[0])
            or children[0].get('file') != '/' + STOCK_LIBRARIES[path]):
        raise VendorError('stock permission file declares more than its reviewed library')
    return children[0].get('name')


# The stock Samsung NFC HAL returns these routes to the NFC stack
# (nfc_hal_getVendorConfig). Stock sends unregistered ISO-DEP AIDs, the NFC-A/B
# default and NFC-F to the SIM (0x83). Route them to the host (0x00, the AOSP
# default). DEFAULT_OFFHOST_ROUTE and OFFHOST_ROUTE_UICC stay, so a registered
# off-host service still reaches the SIM.
NFC_CONFIG_REWRITES = {
    'vendor/etc/libnfc-sec-vendor.conf': {
        'source_sha256': 'f18694ead707eb26e818368edf3e1a854ee86a1408e82f28b1c1ac8d9c40c05c',
        'sha256': '99dc5bbac35db5856987623073a917efa9b183256ac008b6aa55e08fb43e329b',
        'reason': 'Route unregistered ISO-DEP, NFC-F and default listen traffic to the host, not the SIM'},
}


def nfc_config(path, data):
    """Pinned change of the default listen routes from the SIM (0x83) to the host (0x00)."""
    rule = NFC_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('NFC configuration differs from reviewed EU stock input')
    derived = data
    for key in (b'DEFAULT_ROUTE', b'DEFAULT_ISODEP_ROUTE', b'DEFAULT_NFCF_ROUTE'):
        derived, count = re.subn(rb'^' + key + rb'=0x83$', key + b'=0x00', derived, flags=re.M)
        if count != 1:
            raise VendorError('NFC configuration differs from reviewed EU stock input')
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived NFC configuration differs from reviewed result')
    return derived


# The stock sensors multi-HAL configuration also loads the AOSP dynamic-sensor
# sub-HAL, which parses HID sensor descriptors from Bluetooth and USB devices
# (head trackers). The HAL has no hidraw access, so it cannot serve one; only
# the Qualcomm sub-HAL is loaded.
SENSORS_CONFIG_REWRITES = {
    'vendor/etc/sensors/hals.conf': {
        'source_sha256': 'bc557b49cb701087efcf16281e9e394c80a11e49693f144e84fed8e74b2f4f9b',
        'sha256': 'cc212c26215c9a282fc068a481d4f2ed42881f80c721109e731b3c65fcc5a020',
        'reason': 'Load only the Qualcomm sensors sub-HAL, not the AOSP dynamic-sensor (HID) sub-HAL'},
}


def sensors_config(path, data):
    """Pinned removal of the dynamic-sensor sub-HAL from the multi-HAL configuration."""
    rule = SENSORS_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('sensors configuration differs from reviewed EU stock input')
    derived = b''.join(line for line in data.splitlines(keepends=True)
                       if line.strip() != b'sensors.dynamic_sensor_hal.so')
    if [line.strip() for line in derived.splitlines()] != [b'sensors.qsh.so']:
        raise VendorError('derived sensors configuration loads an unreviewed sub-HAL')
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived sensors configuration differs from reviewed result')
    return derived


# The qcacld driver takes its wake-on-WLAN setting from this file and ignores
# the supplicant's WoWLAN triggers. Stock leaves gEnableWoW at the driver
# default 3 (magic packet and pattern match), so any peer on the network can
# wake the phone with a magic packet. 2 keeps the pattern wake-ups and drops
# the magic packet.
WIFI_CONFIG_REWRITES = {
    'vendor/etc/wifi/qca6750/WCNSS_qcom_cfg.ini': {
        'source_sha256': '08b2b77f0f3e10ebf4a8b3ef5394d3900e485077260d069d238d4b8733c84c9e',
        'sha256': '9ec6ad5e13b9bdfceb6fb3c2ae9ca3dc4b3dceff8b0717fd776e81fd0cdbab81',
        'reason': 'No wake-on-LAN magic packet: gEnableWoW=2 keeps pattern wake-ups only'},
}


def wifi_config(path, data):
    """Pinned addition of gEnableWoW=2 before the END marker the driver's parser stops at."""
    rule = WIFI_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('Wi-Fi configuration differs from reviewed EU stock input')
    if re.search(rb'^\s*gEnableWoW\s*=', data, re.M) or len(re.findall(rb'^END$', data, re.M)) != 1:
        raise VendorError('Wi-Fi configuration differs from reviewed EU stock input')
    derived = re.sub(rb'^END$', b'gEnableWoW=2\nEND', data, count=1, flags=re.M)
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived Wi-Fi configuration differs from reviewed result')
    return derived


GNSS_CONFIG_REWRITES = {
    'vendor/etc/izat.conf': {
        'source_sha256': 'faaf2906fb7520b8c348e4f47e797d4a0b574d332cd647cc0c251a3352352c4f',
        'sha256': 'e1f26cf0524ed52d102e27f8efaa490598985455c73158cd4fb1eda257b50c6d',
        'reason': 'Disable Qualcomm cloud positioning, Wi-Fi scan injection and the uninstalled location daemons'},
    'vendor/etc/gps.conf': {
        'source_sha256': 'a89ca530acfa96685d87160ecf61ac49f3a26128dfa24372c4eb917ec7ccdd57',
        'sha256': '29dee8ed4ebde298418da8bd31669eaa2bb162f2085a698e8de767dd6114fbb8',
        'reason': 'Remove the Qualcomm XTRA time server and the diagnostic logging interface; log warnings and errors only'},
}
IZAT_DISABLED_PROCESSES = ('lowi-server', 'xtwifi-client', 'slim_daemon', 'xtra-daemon', 'edgnss-daemon', 'blpsvc')
GNSS_REQUIRED = {
    'vendor/etc/gps.conf': (b'\nLOG_BUFFER_ENABLED = 0\n', b'\nQXDM_LOG = 0\n', b'\nLOC_DIAGIFACE_ENABLED = 0\n',
                            b'\nDEBUG_LEVEL = 2\n'),
    'vendor/etc/izat.conf': (b'\nGTP_MODE=DISABLED\n', b'\nFREE_WIFI_SCAN_INJECT=DISABLED\n',
                             b'\nSUPL_WIFI=DISABLED\n', b'\nWIFI_SUPPLICANT_INFO=DISABLED\n'),
}
GNSS_FORBIDDEN = {
    'vendor/etc/gps.conf': (b'xtracloud', b'izatcloud', b'://'),
    'vendor/etc/izat.conf': (b'xtracloud', b'izatcloud', b'://', b'\nPROCESS_STATE=ENABLED'),
}


def gnss_config(path, data):
    """Pinned privacy and activation edits of the stock GNSS configuration."""
    rule = GNSS_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('GNSS configuration differs from reviewed EU stock input')
    if path.endswith('/izat.conf'):
        derived = data.replace(b'GTP_PRIVACY_VERSION_URL = https://info.izatcloud.net/privacy/version.html\n', b'')
        for key, old in ((b'GTP_MODE', b'SDK'), (b'FREE_WIFI_SCAN_INJECT', b'BASIC'),
                         (b'SUPL_WIFI', b'BASIC'), (b'WIFI_SUPPLICANT_INFO', b'BASIC')):
            derived = derived.replace(b'\n' + key + b'=' + old + b'\n', b'\n' + key + b'=DISABLED\n')
        for name in IZAT_DISABLED_PROCESSES:
            derived = re.sub(rb'(\nPROCESS_NAME=' + re.escape(name.encode()) + rb'\nPROCESS_ARGUMENT=[^\n]*\nPROCESS_STATE=)ENABLED\n',
                             rb'\1DISABLED\n', derived)
    else:
        derived = data.replace(b'#NTP server\nNTP_SERVER=time.xtracloud.net\n', b'')
        derived = derived.replace(b'\nLOC_DIAGIFACE_ENABLED = 1\n', b'\nLOC_DIAGIFACE_ENABLED = 0\n')
        # Warnings and errors only, the level the engine library itself uses on user builds.
        derived = derived.replace(b'\nDEBUG_LEVEL = 3\n', b'\nDEBUG_LEVEL = 2\n')
    if (any(token not in derived for token in GNSS_REQUIRED[path])
            or any(token in derived for token in GNSS_FORBIDDEN[path])):
        raise VendorError('derived GNSS configuration violates its privacy invariants')
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived GNSS configuration differs from reviewed result')
    return derived


# The encoders-only configuration (the user chose no hardware video
# decoding): every decoder stays the platform software decoder in the
# sandboxed mediaswcodec. Two pinned derivations keep the stock Qualcomm Codec2
# service from exposing a hardware decoder by any path:
# - the target specification gets a "codecs-available" list with the five
#   encoders and no decoder. libqcodec2_v4l2codec registers, for store listing
#   and component creation, only the set libqcodec2_platform merges from the
#   decoders, encoders and OptionalCodecs lists; an empty set means every
#   codec, so the invariants below also keep OptionalCodecs empty;
# - the codec list loses its decoder section, so MediaCodec, which creates
#   only what MediaCodecList lists, cannot pick one even if one is registered.
MEDIA_ENCODERS = ('c2.qti.avc.encoder', 'c2.qti.hevc.encoder', 'c2.qti.hevc.encoder.cq',
                  'c2.qti.hevc.encoder.hdr', 'c2.qti.heic.encoder')
# Hardware video decoding for all video (a choice in Settings that is off by
# default, device media/media.mk): a second pair of pinned derivations, the
# _volcano_v1_hwdec variant, which the device selects at boot only when the
# user chose it. It adds the three clear decoders to both files. The
# _volcano_v1_secdec variant is for the switch "Protected video" on its own and
# adds the three secure (DRM) decoders instead. The _volcano_v1_alldec variant
# has both, for "Protected video" next to all video or selected apps. The
# low-latency decoders stay out of all. The device's configuration check
# (media/seccomp) requires exactly these lists in the codec service.
MEDIA_HW_DECODERS = ('c2.qti.avc.decoder', 'c2.qti.hevc.decoder', 'c2.qti.vp9.decoder')
MEDIA_SECURE_DECODERS = ('c2.qti.avc.decoder.secure', 'c2.qti.hevc.decoder.secure', 'c2.qti.vp9.decoder.secure')
MEDIA_ALL_DECODERS = MEDIA_HW_DECODERS + MEDIA_SECURE_DECODERS
MEDIA_HWDEC_COPIES = {
    'vendor/etc/media_codecs_volcano_v1_hwdec.xml': {
        'from': 'vendor/etc/media_codecs_volcano_v1.xml',
        'source_sha256': 'f908ff1aad55132f6838cd8e959f3f13734e3ffae25695151cdd54bbd91c5fb9',
        'sha256': '0f3b4943389ce3928bec0601ed96787e6d44eebcc917359ec22e960b0fea98d3',
        'reason': 'Codec list with hardware decoding for all video: the hardware encoders and the three '
                  'non-secure hardware decoders'},
    'vendor/etc/media_volcano_v1_hwdec/video_system_specs.json': {
        'from': 'vendor/etc/media_volcano_v1/video_system_specs.json',
        'source_sha256': '994abc6e26e3225e3ee64cd6b460817036624a17b78d7a3a9bcb4930e96ccc09',
        'sha256': '2797fd3f359a33c14817544ef88ef2870b3552551f9b53112746fdfe103a253a',
        'reason': 'Target specification with hardware decoding for all video: the five hardware encoders '
                  'and the three non-secure hardware decoders'},
    'vendor/etc/media_codecs_volcano_v1_secdec.xml': {
        'from': 'vendor/etc/media_codecs_volcano_v1.xml',
        'source_sha256': 'f908ff1aad55132f6838cd8e959f3f13734e3ffae25695151cdd54bbd91c5fb9',
        'sha256': 'a5e1dc5669764628ce4de80ebab4afb475ea05cad98240043410fd0cc727c2ac',
        'reason': 'Codec list with hardware decoding for protected video only: the hardware encoders and the '
                  'three secure hardware decoders'},
    'vendor/etc/media_volcano_v1_secdec/video_system_specs.json': {
        'from': 'vendor/etc/media_volcano_v1/video_system_specs.json',
        'source_sha256': '994abc6e26e3225e3ee64cd6b460817036624a17b78d7a3a9bcb4930e96ccc09',
        'sha256': 'f44baabbf6745f7ebc1222bc0edf6032c93a08e63a8f389c3d97341911cddad5',
        'reason': 'Target specification with hardware decoding for protected video only: the five hardware '
                  'encoders and the three secure hardware decoders'},
    'vendor/etc/media_codecs_volcano_v1_alldec.xml': {
        'from': 'vendor/etc/media_codecs_volcano_v1.xml',
        'source_sha256': 'f908ff1aad55132f6838cd8e959f3f13734e3ffae25695151cdd54bbd91c5fb9',
        'sha256': 'a2f2bc02723281b325814f6ad95c64ccec41d8e1b30f5f9e74642c22620fd4a0',
        'reason': 'Codec list with hardware decoding for protected and other video: the hardware encoders and '
                  'the three secure and three non-secure hardware decoders'},
    'vendor/etc/media_volcano_v1_alldec/video_system_specs.json': {
        'from': 'vendor/etc/media_volcano_v1/video_system_specs.json',
        'source_sha256': '994abc6e26e3225e3ee64cd6b460817036624a17b78d7a3a9bcb4930e96ccc09',
        'sha256': '5410b4dd783282834d17549650e5b5c89cd49f6649bf3dffae2777386f13a8c7',
        'reason': 'Target specification with hardware decoding for protected and other video: the five hardware '
                  'encoders and the three secure and three non-secure hardware decoders'},
}
MEDIA_CONFIG_REWRITES = {
    'vendor/etc/media_codecs_volcano_v1.xml': {
        'source_sha256': 'f908ff1aad55132f6838cd8e959f3f13734e3ffae25695151cdd54bbd91c5fb9',
        'sha256': '373025d07ee15041c225bc9e9d883c3074b65b99fc36c5d21a5b7d46f6af899a',
        'reason': 'Drop the hardware decoder section from the codec list; decoding stays in the software codecs'},
    'vendor/etc/media_volcano_v1/video_system_specs.json': {
        'source_sha256': '994abc6e26e3225e3ee64cd6b460817036624a17b78d7a3a9bcb4930e96ccc09',
        'sha256': 'eca3f4cbae94b0a19d4847085544f66501775eb94592f3c5198871a77e8d3dcd',
        'reason': 'List only the five hardware encoders as available, so the Codec2 service registers no decoder'},
}


def media_encoders_only_codec_list(data):
    """Replace the codec list's Decoders section with a note; every other byte stays."""
    derived, count = re.subn(
        rb'\n    <Decoders>\n.*?\n    </Decoders>\n',
        b'\n    <!-- DiamaneOS: no hardware decoders. Decoding stays in the platform\n'
        b'         software codecs (device media/media.mk). -->\n', data, flags=re.S)
    if count != 1:
        raise VendorError('codec list differs from reviewed structure')
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(derived)
    except ET.ParseError:
        raise VendorError('derived codec list is not well formed') from None
    names = [codec.get('name') for codec in root.iter('MediaCodec')]
    if root.findall('Decoders') or sorted(names) != sorted(MEDIA_ENCODERS):
        raise VendorError('derived codec list lists more than the hardware encoders')
    return derived


def media_variant_decoders(path):
    """The decoders of a hardware decoding variant (MEDIA_HWDEC_COPIES), by its path."""
    decoders = {'hwdec': MEDIA_HW_DECODERS, 'secdec': MEDIA_SECURE_DECODERS, 'alldec': MEDIA_ALL_DECODERS}
    return decoders[re.search(r'_volcano_v1_([a-z]+)[./]', path).group(1)]


def media_decoder_codec_list(data, decoders):
    """Keep only the given hardware decoders in the codec list; every other byte stays."""
    if decoders not in (MEDIA_HW_DECODERS, MEDIA_SECURE_DECODERS, MEDIA_ALL_DECODERS):
        raise VendorError('unreviewed hardware decoder')
    section = re.search(rb'\n    <Decoders>\n.*?\n    </Decoders>\n', data, flags=re.S)
    if section is None or data.count(b'<Decoders>') != 1:
        raise VendorError('codec list differs from reviewed structure')
    block = re.compile(rb'        <MediaCodec name="([^"]+)" [^\n]*>\n(?:(?!        </MediaCodec>\n).*\n)*?'
                       rb'        </MediaCodec>\n')
    kept, removed = [], []
    def keep(match):
        name = match.group(1).decode()
        (kept if name in decoders else removed).append(name)
        return match.group(0) if name in decoders else b''
    listed = block.sub(keep, section.group(0))
    if sorted(kept) != sorted(decoders) or not removed:
        raise VendorError('codec list differs from reviewed structure')
    derived = data[:section.start()] + listed + data[section.end():]
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(derived)
    except ET.ParseError:
        raise VendorError('derived codec list is not well formed') from None
    sections = {child.tag: [codec.get('name') for codec in child.iter('MediaCodec')]
                for child in root if child.tag in ('Decoders', 'Encoders')}
    # The secure decoders are listed as requiring secure playback, so MediaCodec
    # never picks one for ordinary video. The clear variant names nothing secure.
    required = {codec.get('name') for codec in root.iter('MediaCodec')
                if any(f.get('name') == 'secure-playback' and f.get('required') == 'true'
                       for f in codec.iter('Feature'))}
    secure = set(decoders) & set(MEDIA_SECURE_DECODERS)
    if (sorted(sections.get('Decoders', [])) != sorted(decoders)
            or sorted(sections.get('Encoders', [])) != sorted(MEDIA_ENCODERS)
            or required != secure
            or (not secure and (b'secure-playback' in derived or b'.secure' in derived))
            or b'low_latency' in derived):
        raise VendorError('derived codec list lists more than the allowed hardware codecs')
    return derived


def media_target_spec_codecs(data):
    """Codec lists of a target specification (JSON with whole-line // comments)."""
    try:
        text = data.decode()
        if '/*' in text:
            raise ValueError('block comment')
        video = json.loads('\n'.join(line for line in text.split('\n')
                                     if not line.lstrip().startswith('//')))['Video']
    except (ValueError, KeyError, TypeError):
        raise VendorError('target specification is not well formed') from None
    return video.get('codecs-available'), video.get('OptionalCodecs')


def media_encoders_only_target_spec(data, decoders=()):
    """Add a codecs-available list naming only the hardware encoders (and the given decoders)."""
    anchor = b'\n        //\n        // Put below optional codecs under "OptionalCodecs" to enable it\n'
    if data.count(anchor) != 1 or b'"codecs-available"' in data:
        raise VendorError('target specification differs from reviewed structure')
    if decoders:
        if set(decoders) == set(MEDIA_HW_DECODERS):
            note = (b'\n        // DiamaneOS: hardware video decoding on. libqcodec2_v4l2codec\n'
                    b'        // registers only the codecs listed here (and under "OptionalCodecs",\n'
                    b'        // which stays empty): the hardware encoders and the non-secure\n'
                    b'        // hardware decoders.\n')
        elif set(decoders) == set(MEDIA_SECURE_DECODERS):
            note = (b'\n        // DiamaneOS: hardware decoding for protected video only.\n'
                    b'        // libqcodec2_v4l2codec registers only the codecs listed here (and\n'
                    b'        // under "OptionalCodecs", which stays empty): the hardware encoders\n'
                    b'        // and the secure hardware decoders.\n')
        elif set(decoders) == set(MEDIA_ALL_DECODERS):
            note = (b'\n        // DiamaneOS: hardware decoding for protected and other video.\n'
                    b'        // libqcodec2_v4l2codec registers only the codecs listed here (and\n'
                    b'        // under "OptionalCodecs", which stays empty): the hardware encoders\n'
                    b'        // and the non-secure and secure hardware decoders.\n')
        else:
            raise VendorError('unreviewed hardware decoder')
        listed = b'\n' + b',\n'.join(b'                "' + name.encode() + b'"' for name in decoders) + b'\n'
    else:
        note = (b'\n        // DiamaneOS: hardware encoders only. libqcodec2_v4l2codec registers\n'
                b'        // only the codecs listed here (and under "OptionalCodecs", which\n'
                b'        // stays empty); decoding stays in the platform software codecs.\n')
        listed = b'\n'
    block = (note + b'        "codecs-available": {\n'
             b'            "decoders": [' + listed + b'            ],\n'
             b'            "encoders": [\n'
             + b',\n'.join(b'                "' + name.encode() + b'"' for name in MEDIA_ENCODERS)
             + b'\n            ]\n'
             b'        },\n')
    derived = data.replace(anchor, block + anchor)
    available, optional = media_target_spec_codecs(derived)
    if available != {'decoders': list(decoders), 'encoders': list(MEDIA_ENCODERS)} or optional != []:
        raise VendorError('derived target specification enables more than the allowed hardware codecs')
    return derived


def media_config(path, data):
    """Pinned encoder-only derivations of the stock codec list and target specification."""
    rule = MEDIA_CONFIG_REWRITES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('media configuration differs from reviewed EU stock input')
    if path.endswith('.xml'):
        derived = media_encoders_only_codec_list(data)
    else:
        derived = media_encoders_only_target_spec(data)
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived media configuration differs from reviewed result')
    return derived


def media_hwdec_config(path, data):
    """Pinned hardware-decoding derivation (MEDIA_HWDEC_COPIES) of a stock media configuration."""
    rule = MEDIA_HWDEC_COPIES[path]
    if hashlib.sha256(data).hexdigest() != rule['source_sha256']:
        raise VendorError('media configuration differs from reviewed EU stock input')
    if path.endswith('.xml'):
        derived = media_decoder_codec_list(data, media_variant_decoders(path))
    else:
        derived = media_encoders_only_target_spec(data, media_variant_decoders(path))
    if hashlib.sha256(derived).hexdigest() != rule['sha256']:
        raise VendorError('derived media configuration differs from reviewed result')
    return derived


def generate(recipe, selection, inputs, output, *, notice_kind, stock, firmware_releases, firmware_inventory,
             firmware_policy, factory_zip, aapt2=None, release_date=None):
    vendor_files.selection(recipe, stock)
    rendered = render(recipe, selection, notice_kind)
    if not isinstance(firmware_releases, bytes) or not firmware_releases:
        raise VendorError('the vendor product needs the firmware release table')
    rendered[FIRMWARE_TABLE] = firmware_releases
    rendered['device-vendor.mk'] += firmware_table_copy()
    camera_features = add_camera_apk_feature(rendered, recipe)
    # Every A/B update carries the A/B firmware of the stock release.
    firmware_plan = firmware.plan(firmware_inventory, firmware_policy)
    update_firmware = firmware.update_partitions(firmware_plan, firmware_policy)
    rendered['device-vendor.mk'] += update_firmware_list(list(update_firmware))
    rendered['Android.mk'] = update_firmware_makefile(list(update_firmware))
    provenance = {'operation': 'fp6-native-product-generation',
                  'recipe_sha256': hashlib.sha256(encoded(recipe)).hexdigest(),
                  'elf_selection_sha256': hashlib.sha256(encoded(selection)).hexdigest(),
                  'renderer_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  'firmware_releases_sha256': hashlib.sha256(firmware_releases).hexdigest(),
                  'notice_kind': notice_kind,
                  # The recipe and selection are those of datad_selection.pair().
                  'datad_selection': True,
                  'update_firmware': {partition: firmware_plan['images'][image]['sha256']
                                      for partition, image in update_firmware.items()}}
    if camera_features:
        provenance['camera_apk_feature'] = camera_features[0]
        if camera_features[1:]:
            provenance['camera_apk_features_also_offered'] = camera_features[1:]
    has_carrier_data = any(row['path'] == carrier_data.APK_PATH for row in recipe['files'])
    if has_carrier_data:
        if aapt2 is None:
            raise VendorError('stock carrier data requires --aapt2')
        provenance['carrier_extractor_sha256'] = hashlib.sha256(
            Path(carrier_data.__file__).read_bytes()).hexdigest()
        provenance['aapt2_sha256'] = hashlib.sha256(Path(aapt2).read_bytes()).hexdigest()
    kept = reachable(selection)
    provenance['uninstalled_optional_libraries'] = sorted(
        r['path'] for r in selection['files'] if r['path'] not in kept)
    provenance['source_interface_replacements'] = sorted(
        r['path'] for r in selection['files']
        if r['path'] in kept and Path(r['path']).name.removesuffix('.so') in SOURCE_INTERFACES)
    identity = hashlib.sha256(encoded(provenance)).hexdigest()
    output = Path(output)
    if output.is_symlink():
        raise VendorError('output root cannot be a symlink')
    output.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd = os.open(output / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        import stat
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise VendorError('invalid product generation lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        generations = output / 'generations'
        if generations.is_symlink():
            raise VendorError('generation root cannot be a symlink')
        generations.mkdir(exist_ok=True, mode=0o750)
        with tempfile.TemporaryDirectory(prefix='.product-', dir=generations) as temporary:
            tree = Path(temporary) / 'tree'
            tree.mkdir()
            vendor_patch = stock_vendor_patch_level(recipe, inputs, temporary, release_date)
            rendered['BoardConfigVendor.mk'] = board_config(vendor_patch)
            provenance['vendor_security_patch'] = vendor_patch
            for item in recipe.get('symlinks', []):
                vendor_files.verify_symlink(inputs, item)
            # The stock APK a feature is named after is the one extracted from the stock image.
            for item in recipe.get('catalog_apps', []):
                vendor_files.verify_input(inputs, item)
            for item in recipe['files']:
                vendor_files.copy_verified(inputs, item, tree / 'files' / item['path'])
            for item in recipe['notices']:
                vendor_files.copy_verified(inputs, item, tree / 'notices' / item['sha256'])
            stage_update_firmware(factory_zip, firmware_inventory, firmware_plan, update_firmware,
                                  Path(temporary) / 'firmware', tree / RADIO_DIRECTORY)
            if has_carrier_data:
                assets, report = carrier_data.extract(tree / 'files' / carrier_data.APK_PATH, aapt2)
                if report['aapt2_sha256'] != provenance['aapt2_sha256']:
                    raise VendorError('carrier extraction tool changed during generation')
                asset_dir = tree / carrier_data.ASSET_DIRECTORY
                asset_dir.mkdir(parents=True)
                for name, data in assets.items():
                    (asset_dir / name).write_bytes(data)
                provenance['carrier_data'] = report
            for item in recipe['files']:
                data_input = any(p.fullmatch(item['path']) for p in LIB64_DATA)
                dsp_input = item['path'].startswith(DSP_DIRECTORIES)
                if not (data_input or dsp_input):
                    continue
                with open(tree / 'files' / item['path'], 'rb') as stream:
                    head = stream.read(20)
                if data_input and head[:4] == b'\x7fELF':
                    raise VendorError('ELF content in a vendor/lib64 data input')
                if dsp_input and (head[:8] != DSP_MACHINE_MAGIC or head[18:20] != (164).to_bytes(2, 'little')):
                    raise VendorError('DSP library input is not a QDSP6 ELF')
            partitions = sorted({i['path'].split('/')[0] for i in recipe['files']})
            archives = {n['input']: n for n in recipe['notices']}
            if (len(archives) != len(partitions)
                    or set(archives) != {p + '/etc/NOTICE.xml.gz' for p in partitions}):
                raise VendorError('FP6 product requires its reviewed stock notice archive')
            for partition in partitions:
                archive = archives[partition + '/etc/NOTICE.xml.gz']
                with gzip.GzipFile(fileobj=io.BytesIO((tree / 'notices' / archive['sha256']).read_bytes())) as stream:
                    notice = stream.read(64 * 1024**2 + 1)
                if len(notice) > 64 * 1024**2:
                    raise VendorError('expanded notice exceeds size limit')
                rendered['NOTICE.xml' if partition == 'vendor' else 'NOTICE-' + partition + '.xml'] = notice
            provenance['derived_files'] = []
            for path, rewrite in AUDIO_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(audio_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in CAMERA_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(camera_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in TELEPHONY_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(telephony_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in TEE_SERVICE_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(tee_service(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in NFC_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(nfc_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in SENSORS_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(sensors_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in WIFI_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(wifi_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in GNSS_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(gnss_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            # The hardware-decoding copies derive from the stock bytes, so they
            # are written before the encoder-only derivation replaces them.
            for path, rewrite in MEDIA_HWDEC_COPIES.items():
                copy = tree / 'files' / path
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(media_hwdec_config(path, (tree / 'files' / rewrite['from']).read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            for path, rewrite in MEDIA_CONFIG_REWRITES.items():
                config = tree / 'files' / path
                config.write_bytes(media_config(path, config.read_bytes()))
                provenance['derived_files'].append({'path': path, **rewrite})
            provenance['stock_shared_libraries'] = {
                path: stock_library_declaration(path, (tree / 'files' / path).read_bytes())
                for path in sorted(STOCK_LIBRARIES) if path in {i['path'] for i in recipe['files']}}
            for path, rewrite in sorted(NEEDED_REWRITES.items()):
                blob = tree / 'files' / path
                blob.write_bytes(needed_rewrite(path, blob.read_bytes()))
                provenance['derived_files'].append({'path': path, 'source_sha256': rewrite['source_sha256'],
                    'sha256': rewrite['sha256'], 'reason': rewrite['reason']})
            for path, rewrite in sorted(SONAME_REWRITES.items()):
                blob = tree / 'files' / path
                blob.write_bytes(soname_rewrite(path, blob.read_bytes()))
                provenance['derived_files'].append({'path': path, 'source_sha256': rewrite['source_sha256'],
                    'sha256': rewrite['sha256'], 'reason': rewrite['reason']})
            for path, rewrite in sorted(STRING_REWRITES.items()):
                blob = tree / 'files' / path
                blob.write_bytes(string_rewrite(path, blob.read_bytes()))
                provenance['derived_files'].append({'path': path, 'source_sha256': rewrite['source_sha256'],
                    'sha256': rewrite['sha256'], 'reason': rewrite['reason']})
            for path, redirect in sorted(IMPORT_REDIRECTS.items()):
                blob = tree / 'files' / path
                blob.write_bytes(import_redirect(path, blob.read_bytes()))
                provenance['derived_files'].append({'path': path, 'source_sha256': redirect['source_sha256'],
                    'sha256': redirect['sha256'], 'reason': redirect['reason']})
            rendered.update({'provenance.json': encoded(provenance), 'recipe.json': encoded(recipe)})
            for name, content in rendered.items():
                (tree / name).write_bytes(content)
            records = {}
            for p in tree.rglob('*'):
                if p.is_file():
                    p.chmod(0o640)
                    records[str(p.relative_to(tree))] = {'bytes': p.stat().st_size,
                        'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
            # Closure records describe authenticated source bytes. Derivations
            # explicitly bind changed output; neither claims runtime acceptance.
            vendor_files.verify_tree(tree, records)
            final = generations / identity
            if final.exists() or final.is_symlink():
                vendor_files.verify_tree(final, records)
            else:
                tree.rename(final)
        inventories = output / 'inventories'
        if inventories.is_symlink():
            raise VendorError('inventory directory cannot be a symlink')
        inventories.mkdir(exist_ok=True, mode=0o750)
        inventory = inventories / (identity + '.json')
        inventory_bytes = encoded(records)
        if inventory.exists() or inventory.is_symlink():
            if inventory.is_symlink() or not inventory.is_file() or inventory.read_bytes() != inventory_bytes:
                raise VendorError('existing product inventory differs')
        else:
            with tempfile.TemporaryDirectory(prefix='.inventory-', dir=inventories) as temporary:
                staged = Path(temporary) / 'inventory.json'
                staged.write_bytes(inventory_bytes)
                staged.rename(inventory)
        target = 'generations/' + identity
        current = output / 'current'
        if not current.is_symlink() or os.readlink(current) != target:
            with tempfile.TemporaryDirectory(prefix='.publish-', dir=output) as temporary:
                link = Path(temporary) / 'current'
                link.symlink_to(target)
                os.replace(link, current)
    return dict(operation='fp6-native-product-generation', status='PASS',
                generation_sha256=identity, inventory_sha256=hashlib.sha256(inventory_bytes).hexdigest(),
                vendor_security_patch=vendor_patch, firmware_releases_sha256=provenance['firmware_releases_sha256'])


def release_date_of(stock, inventory):
    """The release date stock-inputs.json records for the pinned factory package, if any."""
    matches = [a for a in inventory.get('archives', []) if a.get('sha256') == stock['archive_sha256']]
    return matches[0].get('release_date') if len(matches) == 1 else None


def main(argv=None):
    from . import devices
    parser = argparse.ArgumentParser(prog='diamaneos vendor product', description=__doc__)
    devices.argument(parser)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--notice-kind', required=True, help='reviewed Android notice classification')
    parser.add_argument('--aapt2', type=Path, help='aapt2 for selected stock carrier data extraction')
    parser.add_argument('--factory-zip', type=Path, required=True,
                        help='the device maker\'s factory package, for the firmware every update carries')
    args = parser.parse_args(argv)
    device = devices.from_args(parser, args.device)
    try:
        stock = safe_json.load_json(device.path('stock_image_recipe'))
        firmware_inventory = safe_json.load_json(device.path('firmware_inventory'))
        settings = safe_json.load_json(device.path('build'))
        firmware_table = firmware_release.table(firmware_inventory, settings['firmware_release'])
        from . import datad_selection
        recipe, selection = datad_selection.pair(device)
        result = generate(recipe, selection,
            args.inputs, args.output, notice_kind=args.notice_kind, aapt2=args.aapt2, stock=stock,
            firmware_releases=firmware_table,
            firmware_inventory=firmware_inventory,
            firmware_policy=settings['firmware'], factory_zip=args.factory_zip,
            release_date=release_date_of(stock, safe_json.load_json(device.path('stock_inputs'))))
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, KeyError, TypeError, OSError, EOFError, safe_json.JsonError):
        print('ERROR: unable to authenticate or publish native product inputs')
        return 2
