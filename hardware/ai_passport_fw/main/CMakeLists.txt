idf_component_register(
    SRCS "main.c"
         "wifi_sta.c"
         "wifi_config.c"
         "wifi_portal.c"
         "net_client.c"
         "audio_io.c"
         "ui.c"
    INCLUDE_DIRS "."
    REQUIRES bsp esp_wifi esp_event esp_netif nvs_flash esp_timer driver
             esp_driver_gpio esp_http_server json lwip
)
