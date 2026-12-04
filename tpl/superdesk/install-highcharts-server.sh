if [ `_get_json_value analytics` == "true" ]; then
    # Switch to NodeJS v22 (as highcharts-export-server doesn't work on older versions)
    {{>build-node-version.sh}}

    if ! install-highcharts-server; then
        echo "WARNING: Failed to install highcharts-export-server."
    else
        echo "Highcharts export server installed successfully."
    fi
fi