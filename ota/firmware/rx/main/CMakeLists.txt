idf_component_register(SRCS "csi_rx.c" "csi_packet.c" "channel_ack.c" "wifi_setup.c"
    "https_upload.c" "rx_settings.c" "ota_update.c"
    INCLUDE_DIRS "." "../.."
    REQUIRES esp_wifi esp_event esp_netif nvs_flash esp_http_client mbedtls esp_hw_support
             esp_system heap wifi_provisioning bt esp_driver_uart esp_timer app_update
             esp_app_format bootloader_support json esp_driver_gpio)

if(EXISTS "${PROJECT_DIR}/secrets/ota-ca.pem")
    target_add_binary_data(${COMPONENT_LIB} "${PROJECT_DIR}/secrets/ota-ca.pem" TEXT)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE CSI_OTA_LOCAL_CA=1)
endif()

if(CSI_CAPTURE_RATE)
    target_compile_definitions(${COMPONENT_LIB} PRIVATE CSI_CAPTURE_RATE=1)
endif()
