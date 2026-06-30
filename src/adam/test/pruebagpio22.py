from gpiozero import DigitalInputDevice
from time import sleep

# GPIO 22 como entrada
# pull_up=False activa resistencia pull-down interna
pin = DigitalInputDevice(22, pull_up=False)

print("Leyendo GPIO22... Presiona Ctrl+C para salir.")
cont = 0
try:
    while True:
        if pin.value == 1:
            print(f"{cont} GPIO22: ALTO (1 / HIGH)")
        else:
            print(f"{cont} GPIO22: BAJO (0 / LOW)")
        sleep(0.5)
        cont += 1

except KeyboardInterrupt:
    print("\nPrograma terminado.")
