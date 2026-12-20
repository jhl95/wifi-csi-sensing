idf_component_register(SRCS "csi_rx.c" "csi_packet.c" "channel_ack.c" "wifi_setup.c" "https_upload.c"
    INCLUDE_DIRS "." "../.."
    REQUIRES esp_wifi esp_event esp_netif nvs_flash esp_http_client mbedtls esp_hw_support esp_system heap wifi_provisioning bt esp_driver_uart)
