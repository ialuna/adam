from gpiozero import DigitalOutputDevice
from time import sleep

# Pines BCM
PIN_A = 12
PIN_B = 23

# Salidas digitales
a = DigitalOutputDevice(PIN_A, initial_value=False)
b = DigitalOutputDevice(PIN_B, initial_value=False)


def stop_motor():
    """Detiene el motor."""
    a.off()
    b.off()
    print("Motor detenido")


def move_forward():
    """Gira el motor hacia un lado."""
    print("Motor girando hacia un lado durante 10 segundos...")
    a.on()
    b.off()
    sleep(10)
    stop_motor()


def move_backward():
    """Gira el motor hacia el otro lado."""
    print("Motor girando hacia el otro lado durante 10 segundos...")
    a.off()
    b.on()
    sleep(10)
    stop_motor()


try:
    print("Iniciando prueba del motor...")

    # Primero se asegura de que el motor esté detenido
    stop_motor()
    sleep(1)

    # Gira hacia un lado 10 segundos
    move_forward()

    # Para 5 segundos
    print("Esperando 5 segundos...")
    sleep(5)

    # Gira hacia el otro lado 10 segundos
    move_backward()

    print("Prueba finalizada.")

finally:
    # Apagar todo por seguridad
    stop_motor()
    a.close()
    b.close()
    print("Pines apagados y programa terminado.")