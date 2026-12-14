# **Marstek Device Local API**（Rev 4.0）

​		The Local API is provided "as is" for local use only. Use at your own risk. Marstek is not liable for any damages, data loss, or legal issues caused by your use of the API. You are responsible for lawful and appropriate use.

# Ⅰ. Preface

**Welcome!**

​		This document provides an introduction to the Open API for Marstek devices, which is available to device owners and enables integration with third-party systems.

​		While Marstek offers an official mobile app and cloud services, this Open API is designed for advanced users who wish to gain greater control over their devices and seamlessly integrate them into other management platforms.

# Ⅱ. General Description

Marstek devices communicate with third-party systems over a Local Area Network \(LAN\). Before using this API, please ensure that:

1. The Marstek device is properly connected to your home network.
2. The Open API feature has been enabled via the Marstek mobile app.

​		Please note that different Marstek models may support only a subset of the commands described in this documentation. Additionally, enabling the Open API may cause certain built-in features of the device to be disabled in order to prevent command conflicts. For detailed information about supported commands and any functional limitations for specific models, please refer to **Chapter 4** of this document.

## 2.1 First-Time Use

### 2.1.1 API over UDP

When users first use the Open API \(Local API\) service, they need to follow the configuration process below:

1. Connect the device to power and turn it on;
2. Use the Marstek APP to connect and bind the device, and configure the WiFi network for the device or connect it to the Ethernet;
3. Enable the device's Local API feature in the APP, and set the UDP port number. The recommended range is 49152 to 65535; the default is 30000.

After completing the above operations, the Marstek device can normally receive UDP commands from the same local area network.

## 2.2 Protocol Format

The protocol utilizes the JSON format, with commands primarily categorized into query commands, configuration commands, and certain special commands.

**Command Format**

| **Property** | **Type** | **Description** |
| --- | --- | --- |
| id | number or string | Identifier of this request. |
| method | string | Name of the procedure to be called. |
| params | object | Parameters that the method takes. |

**Example**

```
{
    "id": 0,
    "method": "string",
    "params": {
        "id":0
    }
}
```

**Device Response Format**

| **Property** | **Type** | **Description** |
| --- | --- | --- |
| id | number or string | Identifier of this request. |
| src | string | Name of the source of the request. |
| result | object | Parameters that the method takes. |

**Example response on success**

```
{
    "id": 0,
    "src": "device",
    "result": {
        "id":0
    }
}
```

**Example response on error**

```
{
    "id": 0,
    "src": "Venus-24215ee580e7",
    "error": {
        "code": -32700,
        "message": "Parse error",
        "data": 402
    }
}
```

## 2.3 Discovering Devices

### 2.3.1 API over UDP

​		To discover Marstek devices within the LAN, a UDP broadcast is utilized. The broadcast content is as follows:

```
{
    "id": 0,
    "method": "Marstek.GetDevice",
    "params": {
        "ble_mac":"0"
    }
}
```

​		If there are Marstek devices within the LAN, taking Venus C as an example, the following response will be received:

```
{
    "id": 0,
    "src": "VenusC-123456789012",
    "result": {
        "device":"VenusC",
        "ver":111,
        "ble_mac":"123456789012",
        "wifi_mac":"123456789012",
        "wifi_name":"MY_HOME",
        "ip":"192.168.1.11"
    }
}
```

- The device's IP address can be directly obtained from the Marstek APP or the home router. If this functionality is to be used on a long-term basis, it is recommended to configure the device with a static IP address.\*

## 2.4 Result Codes

​		This section describes the status information returned when a sent API message is detected to be illegal or abnormal.

### 2.4.1 Predefined Error Codes

| **Code** | **Message** | **Trigger Scenario** |
| --- | --- | --- |
| -32700 | Parse error | Invalid JSON was received \(e.g. mismatched brackets, encoding error\) |
| -32600 | Invalid Request | The JSON structure is illegal \(e.g. the `method` field is missing\) |
| -32601 | Method not found | The requested method does not exist or is not implemented |
| -32602 | Invalid params | Parameter type/format error \(e.g. an integer is required but a string was passed\) |
| -32603 | Internal error | Internal server processing exception \(not a business-logic issue, e.g. memory overflow\) |

​		The remainder of the space is available for application defined errors.

### 2.4.2 Custom Status Codes

| **Status Code** | **Description** |
| --- | --- |
| 401 | Data is empty |
| 402 | Start of the JSON message `{` not found |
| 403 | Abnormal JSON message format, or UDP frame loss |
| 404 | Key name `id` not found |
| 405 | Value of `id` is invalid |
| 406 | Value of `id` is too long; the length must be less than 32 |
| 407 | Wrong type of `id` value; only integer and string data are supported |
| 408 | Key name `method` not found |
| 409 | Value of `method` is invalid |
| 410 | Key name `params` not found |
| 411 | Key name `ble_mac` not found |
| 412 | Key name `id` in `params` not found |
| 413 | Value of `id` in `params` is invalid |
| 414 | Value of `id` in `params` is too long; the length must be less than 32 |
| 415 | Wrong type of `id` value in `params`; only integer and string are supported |
| 416 | Key name `config` not found |
| 417 | Key name `ssid` not found |
| 418 | Value of `ssid` is invalid |
| 419 | Key name `pass` not found |
| 420 | Value of `pass` is invalid |
| 421 | Abnormal length of the WiFi provisioning information |
| 422 | Key name `mode` not found |
| 423 | Value of `mode` is invalid |
| 424 | This function is not supported |
| 425 | Unknown method |
| 426 | The parameter value to be set is invalid |

**Example of a result code response**

```
{
    "id": 0,
    "src": "Venus-24215ee580e7",
    "error": {
        "code": -32700,
        "message": "Parse error",
        "data": 402
    }
}
```

# Ⅲ. Components

This chapter mainly introduces the components and services supported by the Marstek device.

## 3.1 Marstek

Marstek contains some basic information about the product, and is mainly used for discovering devices and querying basic device information.

- `Marstek.GetDevice`: Locate Marstek devices on the local area network.
- `Marstek.GetStatus`: Query the basic operating information of the device. *\(pending\)*

### 3.1.1 Marstek.GetDevice

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| ble\_mac | *string* | Valid MAC, can be used to identify a specific device. |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| device | *string* | Device model |
| ver | *number* | Device firmware version |
| ble\_mac | *string* | Bluetooth MAC |
| wifi\_mac | *string* | WiFi MAC |
| wifi\_name | *string* | WiFi name |
| ip | *string* | Device IP |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "Marstek.GetDevice",
    "params": {
        "ble_mac":"123456789012"
    }
}
```

**Response:**

```
{
    "id": 0,
    "src": "VenusC-123456789012",
    "result": {
        "device":"VenusC",
        "ver":111,
        "ble_mac":"123456789012",
        "wifi_mac":"012123456789",
        "wifi_name":"MY_HOME",
        "ip":"192.168.1.11"
    }
}
```

## 3.2 WiFi

The WiFi component is mainly used for configuring the device's WiFi and obtaining the device's basic network information.

- `Wifi.GetStatus`: Obtain the device's basic network information.
- `Wifi.SetConfig`: Configure the device's WiFi.

### 3.2.1 Wifi.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |
| wifi\_mac | *string* | WiFi MAC |
| ssid | *string or null* | WiFi name |
| rssi | *number* | WiFi signal strength |
| sta\_ip | *string or null* | Device IP |
| sta\_gate | *string or null* | Gateway |
| sta\_mask | *string or null* | Subnet mask |
| sta\_dns | *string or null* | DNS |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Wifi.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "VenusC-mac",
    "result": {
        "id": 0,
        "wifi_mac": "620b0c877705",
        "ssid":"Hame",
        "rssi": -59,
        "sta_ip":"192.168.137.41",
        "sta_gate":"192.168.137.1",
        "sta_mask":"255.255.255.0",
        "sta_dns":"192.168.137.1"
    }
}
```

## 3.3 Bluetooth

The BLE \(Bluetooth\) component can view the Bluetooth-related information of the device.

- `BLE.GetStatus`: Check the Bluetooth connection status of the device.

### 3.3.1 BLE.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| state | *string* | Bluetooth state |
| ble\_mac | *string* | Bluetooth MAC |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "BLE.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "VenusC-mac",
    "result": {
        "id": 0,
        "state":"connect",
        "ble_mac":"50cf14640fac"
    }
}
```

## 3.4 Battery

The Bat \(Battery\) component contains basic information about the device's battery.

- `Bat.GetStatus`: Query the device's battery information and operating status.

### 3.4.1 Bat.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |
| soc | *string* | soc |
| charg\_flag | *boolean* | Charging permission flag |
| dischrg\_flag | *boolean* | Discharge permission flag |
| bat\_temp | *number or null* | Battery temperature, \[°C\] |
| bat\_capacity | *number or null* | Battery remaining capacity, \[Wh\] |
| rated\_capacity | *number or null* | Battery rated capacity, \[Wh\] |
| bat\_soh | *number or null* | Battery state of health, \[%\]. Currently only VE3 |
| bat\_total\_input\_energy | *number or null* | Total battery input energy, \[0.1 kWh\] |
| bat\_total\_output\_energy | *number or null* | Total cumulative battery output energy, \[0.1 kWh\] |
| backup\_input\_energy | *number or null* | Total cumulative backup input energy, \[0.001 kWh\] |
| backup\_output\_energy | *number or null* | Total cumulative backup output energy, \[0.001 kWh\] |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Bat.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "VNSE3-0-60323bac5ef6",
    "result": {
        "id": 0,
        "soc": 29,
        "charg_flag": true,
        "dischrg_flag": true,
        "bat_temp": 25.0,
        "bat_capacity": 1489.0,
        "rated_capacity": 5120.0,
        "bat_soh": 99.0,
        "bat_total_input_energy": 1220,
        "bat_total_output_energy": 975,
        "backup_input_energy": 0,
        "backup_output_energy": 0
    }
}
```

## 3.5 PV

The PV \(Photovoltaic\) component contains the photovoltaic information connected to the device.

- `PV.GetStatus`: Query the device's connected photovoltaic information and power generation status.

### 3.5.1 PV.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |
| pv\_power | *number* | Photovoltaic charging power, \[W\] |
| pv\_voltage | *number* | Photovoltaic charging voltage, \[V\] |
| pv\_current | *number* | Photovoltaic charging current, \[A\] |
| pv\_state | *number* | Photovoltaic status. 1: Working; 0: Not working |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "PV.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "VenusA-bc2a33602376",
    "result": {
        "id": 0,
        "pv1_power": 0,
        "pv1_voltage": 0,
        "pv1_current": 0,
        "pv1_state": 0,
        "pv2_power": 0,
        "pv2_voltage": 0,
        "pv2_current": 0,
        "pv2_state": 0,
        "pv3_power": 0,
        "pv3_voltage": 0,
        "pv3_current": 0,
        "pv3_state": 0,
        "pv4_power": 234,
        "pv4_voltage": 14,
        "pv4_current": 15,
        "pv4_state": 1
    }
}
```

## 3.6 ES

The ES \(Energy System\) component contains the device's basic power information and energy statistics, and can configure or monitor the device's operating status.

1. `ES.GetStatus`: Query the device's basic electrical energy information.
2. `ES.SetMode`: Configure the device's operating mode.
3. `ES.GetMode`: Get information about the operating mode of the device.

### 3.6.1 ES.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number or *null* | ID of Instance |
| bat\_soc | number or *null* | Total battery SOC, \[%\] |
| bat\_cap | number or *null* | Total battery capacity, \[Wh\] |
| pv\_power | number or *null* | Solar charging power, \[W\] |
| ongrid\_power | number or *null* | Grid-tied power, \[W\] |
| offgrid\_power | number or *null* | Off-grid power, \[W\] |
| bat\_power | number or *null* | Battery power, \[W\] |
| total\_pv\_energy | number or *null* | Total solar energy generated, \[0.01 KWh\] |
| total\_grid\_output\_energy | number or *null* | Total grid output energy, \[Wh\] |
| total\_grid\_input\_energy | number or *null* | Total grid input energy, \[Wh\] |
| total\_load\_energy | number or *null* | Total load \(or off-grid\) energy consumed,\[Wh\] |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "ES.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
	"id":	1,
	"src":	"VNSE3-0-2cf8ec6c466a",
	"result":	{
		"id":	0,
		"bat_soc":	9,
		"bat_cap":	5120,
		"pv_power":	0,
		"ongrid_power":	-796,
		"offgrid_power":	0,
		"bat_power":	729,
		"total_pv_energy":	0,
		"total_grid_output_energy":	197389,
		"total_grid_input_energy":	272368,
		"total_load_energy":	0
	}
}
```

### 3.6.2 ES.SetMode

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| config | object | Config Parameters |

**Object: config**

| **Property \(config\)** | **Type** | **Description** |
| --- | --- | --- |
| mode | *string* | Device operating mode, including the following: "Auto"; "AI"; "Manual"; "Passive"; "UPS". |
| auto\_cfg | *object* | Configuration parameters for Auto mode |
| ai\_cfg | *object* | Configuration parameters for AI mode |
| manual\_cfg | *object* | Configuration parameters for Manual mode |
| passive\_cfg | *object* | Configuration parameters for Passive mode |
| ups\_cfg | *object* | Configuration parameters for Ups mode |

**Object: auto\_cfg**

| **Property \(auto\_cfg\)** | **Type** | **Description** |
| --- | --- | --- |
| enable | number | ON: 1; OFF: Set another mode |

**Object: ai\_cfg**

| **Property \(ai\_cfg\)** | **Type** | **Description** |
| --- | --- | --- |
| enable | number | ON: 1; OFF: Set another mode |

**Object: manual\_cfg**

| **Property \(manual\_cfg\)** | **Type** | **Description** |
| --- | --- | --- |
| time\_num | number | Time period serial number, Venus C/E supports 0-9 |
| start\_time | *string* | Start time, hours: minutes, \[hh:mm\] |
| end\_time | *string* | End time, hours: minutes, \[hh:mm\] |
| week\_set | number | Week, a byte 8 bits, the low 7 bits effective, the highest invalid, 0000 0001 \(1\) on behalf of Monday open, 0000 0011 \(3\) on behalf of Monday and Tuesday open, 0111 1111 \(127\) on behalf of the whole week open |
| power | number | Setting power,\[W\] |
| enable | number | ON: 1; OFF: 0 |

**Object: passive\_cfg**

| **Property \(passive\_cfg\)** | **Type** | **Description** |
| --- | --- | --- |
| power | number | Setting power,\[W\] |
| cd\_time | number | Power countdown,\[s\] |

**Object: ups\_cfg**

| **Property \(ups\_cfg\)** | **Type** | **Description** |
| --- | --- | --- |
| enable | number | ON: 1; OFF: 0 |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | "true":succeeded in setting; "false":failed in setting |

**Example**

**Sending:**

```
/* Auto Mode Example */
{
    "id": 1,
    "method": "ES.SetMode",
    "params": {
        "id": 0,
        "config": {
            "mode": "Auto",
            "auto_cfg": {
                "enable": 1
            }
        }
    }
}

/* AI Mode Example */
{
    "id": 1,
    "method": "ES.SetMode",
    "params": {
        "id": 0,
        "config": {
            "mode": "AI",
            "ai_cfg": {
                "enable": 1
            }
        }
    }
}

/* Manual Mode Example */
{
    "id": 1,
    "method": "ES.SetMode",
    "params": {
        "id": 0,
        "config": {
            "mode": "Manual",
            "manual_cfg": {
                "time_num": 1,
                "start_time": "08:30",
                "end_time": "20:30",
                "week_set": 127,
                "power": 100,
                "enable": 1
            }
        }
    }
}

/* Passive Mode Example */
{
    "id": 1,
    "method": "ES.SetMode",
    "params": {
        "id": 0,
        "config": {
            "mode": "Passive",
            "passive_cfg": {
                "power": 100,
                "cd_time": 300
            }
        }
    }
}

/* UPS Mode Example */
{
    "id": 1,
    "method": "ES.SetMode",
    "params": {
        "id": 0,
        "config": {
            "mode": "UPS",
            "ups_cfg": {
                "enable": 1
            }
        }
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.6.3 ES.GetMode

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| mode | String | Auto: Auto mode; AI: AI mode; Manual: manual mode; Passive: Passive control mode |
| ongrid\_power | *number or null* | Grid-tied power, \[W\] |
| offgrid\_power | *number or null* | Off-grid power, \[W\] |
| bat\_soc | *number or null* | SOC, \[%\] |
| ct\_state | *number or null* | CT Status. 0: Not connected; 1: Connected. Note: Effective in Auto mode and AI mode. |
| a\_power | *number or null* | Phase A Power, \[W\]. Note: Effective in Auto mode and AI mode |
| b\_power | *number or null* | Phase B Power, \[W\]. Note: Effective in Auto mode and AI mode |
| c\_power | *number or null* | Phase C Power, \[W\]. Note: Effective in Auto mode and AI mode |
| total\_power | *number or null* | CT total power, \[W\]. Note: Effective in Auto mode and AI mode |
| input\_energy | *number or null* | Cumulative Input Energy \[0.1 Wh\] . Note: Effective in Auto mode and AI mode |
| output\_energy | *number or null* | Total cumulative output energy \[0.1 Wh\] . Note: Effective in Auto mode and AI mode |

**Object: Manu Mode**

| **Property \(Manu Mode\)** | **Type** | **Description** |
| --- | --- | --- |
| manual\_cfg | string | time\_num： start\_time\(hour\) \| start\_time\(minute\) \| end\_time\(hour\) \| end\_time\(minute\) \| week\_set \| power \| enable |

**Detailed explanations of each item :**

| **Property \(Manu Mode\)** | **Type** | **Description** |
| --- | --- | --- |
| time\_num | number | Time period serial number \(0-9 supported\) |
| enable | number | ON: 1; OFF: 0 |
| week\_set | number | Week, a byte 8 bits, the low 7 bits effective, the highest invalid, 0000 0001 \(1\) on behalf of Monday open, 0000 0011 \(3\) on behalf of Monday and Tuesday open, 0111 1111 \(127\) on behalf of the whole week open |
| start\_time | string | Start time, hours: minutes, \[hh:mm\] |
| end\_time | string | End time, hours: minutes, \[hh:mm\] |
| power | number | Setting power, \[W\] |

**Object: Passive Mode**

| **Property \(Passive Mode\)** | **Type** | **Description** |
| --- | --- | --- |
| cd\_time | number | Duration, \[s\] |
| remain\_time | number | Remaining time, \[s\] |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "ES.GetMode",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
/* Auto Mode Example */
{
    "id": 1,
    "src": "VenusA-bc2a33602376",
    "result": {
        "id": 0,
        "mode": "Auto",
        "ongrid_power": 0,
        "offgrid_power": 0,
        "bat_soc": 99,
        "ct_state": 1,
        "a_power": 0,
        "b_power": -1,
        "c_power": 0,
        "total_power": -1,
        "input_energy": 760400,
        "output_energy": 372700
    }
}

/* AI Mode Example */
{
    "id": 1,
    "src": "VNSE3-0-60323bac5ef6",
    "result": {
        "id": 0,
        "mode": "AI",
        "ongrid_power": 0,
        "offgrid_power": 0,
        "bat_soc": 31,
        "ct_state": 0,
        "a_power": 0,
        "b_power": 0,
        "c_power": 0,
        "total_power": 0,
        "input_energy": 0,
        "output_energy": 0
    }
}
/* Manu Mode Example*/
{
	"id":	1,
	"src":	"VNSE3-0-ccc837b39b4d",
	"result":	{
		"id":	0,
		"mode":	"Manual",
		"ongrid_power":	0,
		"offgrid_power":	0,
		"bat_soc":	56,
		"manual_cfg":	"tim_0:0|0|23|0|127|-2500|0 tim_1:0|0|23|0|127|2500|0 tim_2:0|0|6|0|127|100|0 tim_3:0|0|6|0|127|-2500|0 tim_4:1|59|23|45|127|2500|0 tim_5:5|59|19|59|127|2500|0 tim_6:5|58|6|59|127|2500|0 tim_7:2|41|11|15|127|2500|0 tim_8:18|51|23|29|127|2500|0 tim_9:15|30|20|30|127|2500|1 "
	}
}

/* UPS Mode Example*/
{
	"id":	1,
	"src":	"VNSE3-0-60323bac5ef6",
	"result":	{
		"id":	0,
		"mode":	"UPS",
		"ongrid_power":	-2489,
		"offgrid_power":	500,
		"bat_soc":	31
	}
}
/* Passive Mode Example*/
{
	"id":	1,
	"src":	"VNSE3-0-60323bac5ef6",
	"result":	{
		"id":	0,
		"mode":	"Passive",
		"ongrid_power":	100,
		"offgrid_power":	0,
		"bat_soc":	32,
		"power":	100,
		"cd_time":	300,
		"remain_time":	292
	}
}
```

## 3.7 EM

The Energy Meter \(EM\) module contains status information and power measurement data from the energy meter, or data obtained from the current transformer \(CT\).

- `EM.GetStatus`: Queries the basic status and data information of the energy meter.

### 3.7.1 EM.GetStatus

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or* *null* | ID of Instance |
| ct\_state | *number or* *null* | CT \(Current Transformer\) status: 0: Not connected; 1: Connected |
| a\_power | *number or* *null* | Phase A power,\[W\] |
| b\_power | *number or* *null* | Phase B power,\[W\] |
| c\_power | *number or* *null* | Phase C power,\[W\] |
| total\_power | *number or* *null* | Total power,\[W\] |
| input\_energy | *number or* *null* | Cumulative Input Energy \[Wh\] \(\*0.1\) |
| output\_energy | *number or* *null* | Total cumulative output energy \[Wh\] \(\*0.1\) |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "EM.GetStatus",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "VenusA-bc2a33602376",
    "result": {
        "id": 0,
        "ct_state": 1,
        "a_power": 0,
        "b_power": -1,
        "c_power": 0,
        "total_power": -1,
        "input_energy": 760300,
        "output_energy": 372000
    }
}
```

## 3.8 SYS

Includes some common system control commands, like DOD and Bluetooth lock features.

### 3.8.1 DOD.SET

This chapter contains the DOD configuration instructions. The device's default DOD value is 88, with a setting range of 30-88.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| value | number | DOD Value \(range 30-88\) |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "DOD.SET",
    "params": {
        "value": 36
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.2 Ble.Adv

This chapter covers the Bluetooth lock feature, including turning Bluetooth broadcasting on and off.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| enable | number | 1: enable; 0: disable |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "Ble.Adv",
    "params": {
        "enable": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.3 Led.Ctrl

This chapter covers the LED functions of the switchgear panel.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| state | number | 1: on; 0: off |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "Led.Ctrl",
    "params": {
        "state": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.4 Set.Ver

This chapter includes settings for charge and discharge power version information, excluding the Swiss-wheel 600 W configured devices.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| version | number | 0 : 2500W, 1 : 800W, 2 : 600W\(special\), 3 : 2200W\(VD\), 4 : 1200W\(VA\), 5 : 1500W\(VA\) |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "Set.Ver",
    "params": {
        "version": 2500
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.5 Reset.Factory

This chapter includes information on resetting to factory settings.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| type | number | 1. Reset to factory settings, clear accumulated data<br>2. Reset to factory settings, keep accumulated data |

**Example**

**Sending:**

```
{
    "id": 0,
    "method": "Reset.Factory",
    "params": {
        "type": 1
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.6 Sys.GetInfo

This chapter includes system settings and some device-related information, as detailed in the table below.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| dod | number | DOD Value |
| ble\_state | number | Bluetooth connection status. 0: disconnected; 1: connected |
| ble\_adv\_en | number | \(Bluetooth lock\) enabled. 0: off; 1: on |
| led\_state | number | LED light status. 1: on; 0: off |
| ems\_app\_ver | number | EMS version |
| boot\_ver | number | Boot version |
| set\_ver | number | Power version\( 0 : 2500W, 1 : 800W, 2 : 600W\(special\), 3 : 2200W\(VD\), 4 : 1200W\(VA\), 5 : 1500W\(VA\) \) |
| bms\_ver | number | BMS version |
| inv\_ver | number | INV version |
| max\_charge\_power | number | Max charge power \[W\] |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Sys.GetInfo",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
	"id":	1,
	"src":	"VNSE3-0-2cf8ec6c466a",
	"result":	{
		"id":	0,
		"dod":	60,
		"ble_state":	0,
		"ble_adv_en":	0,
		"led_state":	1,
		"ems_app_ver":	1516,
		"boot_ver":	18,
		"set_ver":	2,
		"bms_ver":	115,
		"inv_ver":	2111,
		"max_charge_power":	800
	}
}

```

### 3.8.7 Sys.Reboot

This chapter contains device-related reboot interfaces, including EMS, BMS and INV reboot.

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| type | *number or null* | 1: EMS; 2: INV; 3: BMS |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Sys.Reboot",
    "params": {
        "type": 1
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "set_result": true
    }
}
```

### 3.8.8 Time.Set

This chapter covers the content of setting device time:

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| year | number | year |
| month | number | month |
| day | number | day |
| hour | number | hour |
| minute | number | minute |
| second | number | second |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 1, 
    "method": "Time.Set", 
    "params": {
        "year": 2026, 
        "month": 11, 
        "day": 13, 
        "hour": 17, 
        "minute": 10, 
        "second": 0
    }
}
```

**Response:**

```
{
	"id":	1,
	"src":	"VNSE3-0-2cf8ec6c466a",
	"result":	{
		"id":	0,
		"set_result":	true
	}
}
```

### 3.8.9 Time.Get

This chapter covers the content related to obtaining device time:

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| year | number | year |
| month | number | month |
| day | number | day |
| hour | number | hour |
| minute | number | minute |
| second | number | second |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Time.Get",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
	"id":	1,
	"src":	"VNSE3-0-2cf8ec6c466a",
	"result":	{
		"id":	0,
		"year":	2026,
		"month":	11,
		"day":	13,
		"hour":	17,
		"minute":	10,
		"second":	17
	}
}
```

### 3.8.10 Set.MaxChargePower

This chapter covers the setting of the maximum charging power for the device:

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |
| power | number | MaxChargePower \[W\] |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| set\_result | boolean | true: Success; false: Failure |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Set.MaxChargePower",
    "params": {
        "power": 2500
    }
}
```

**Response:**

```
{
	"id":	1,
	"src":	"VNSE3-0-60323bac4759",
	"result":	{
		"set_result":	true
	}
}
```

## 3.9 Energy

This chapter contains information queries about the device's cumulative charge and discharge energy.

- `Energy.GetData`: Query the device's cumulative charge/discharge energy statistics.

### 3.9.1 Energy.GetData

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| day\_charge | number | Daily cumulative charge energy, \[0.01 kWh\] |
| day\_discharge | number | Daily cumulative discharge energy, \[0.01 kWh\] |
| mon\_charge | number | Monthly cumulative charge energy, \[0.01 kWh\] |
| mon\_discharge | number | Monthly cumulative discharge energy, \[0.01 kWh\] |
| total\_charge | number | Total cumulative charge energy, \[0.01 kWh\] |
| total\_discharge | number | Total cumulative discharge energy, \[0.01 kWh\] |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Energy.GetData",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
    "id": 1,
    "src": "Venus-mac",
    "result": {
        "id": 0,
        "day_charge": 12,
        "day_discharge": 45,
        "mon_charge": 380,
        "mon_discharge": 1120,
        "total_charge": 5600,
        "total_discharge": 18400
    }
}
```

## 3.10 ERR

This chapter contains device-related error codes and alarm information. For the meaning of specific error information, please refer to the error code table.

- `Err.Get`: Query the device error codes and alarm information.

### 3.10.1 Err.Get

**Sending:**

| **Property \(params\)** | **Type** | **Description** |
| --- | --- | --- |
| id | *number or null* | ID of Instance |

**Response:**

| **Property \(result\)** | **Type** | **Description** |
| --- | --- | --- |
| id | number | ID of Instance |
| EMS\_ERR | number | EMS error code |
| BMS\_ERR | number | BMS error code |
| INV\_ERR | number | INV error code |
| MPPT\_ERR | number | MPPT error code |

**Example**

**Sending:**

```
{
    "id": 1,
    "method": "Err.Get",
    "params": {
        "id": 0
    }
}
```

**Response:**

```
{
  "id": 1,
  "src": "VNSE3-0-3c1acc36b327",
  "result": {
    "id": 0,
    "EMS_ERR": "0x800",
    "BMS_ERR": "0x0",
    "INV_ERR": "0x0",
    "MPPT_ERR": "0x0"
  }
}
```

# IV. Devices

This chapter will describe the extent of support for the components and services in this API documentation by different Marstek devices, as well as some proprietary information.

## 4.1 Venus C/E

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. ES
6. EM
7. SYS
8. energy
9. ERR

## 4.2 Venus D/Venus A/Venus E PRO

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. PV
6. ES
7. EM
8. SYS
9. Energy
10. ERR

## 4.3 Venus E mini

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. ES
6. EM
7. SYS（DOD、Ble.Adv、Led.Ctrl）

## 4.4 Venus G

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. PV
6. ES
7. EM
8. SYS（DOD、Led.Ctrl、Ble.Adv、Time.Set、Time.Get、Reset.Factory）

## 4.5 Venus X

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. PV
6. ES
7. EM
8. SYS（DOD、Ble.Adv、Reset.Factory）

## 4.6 Mars se

1. Marstek
2. WiFi
3. Bluetooth
4. Battery
5. PV
6. ES
7. EM
8. SYS（DOD、Ble.Adv、Reset.Factory）