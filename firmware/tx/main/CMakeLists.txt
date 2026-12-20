idf_component_register(SRCS "probe_tx.c" INCLUDE_DIRS "." "../.."
    REQUIRES esp_wifi esp_event esp_netif nvs_flash esp_system esp_hw_support)
