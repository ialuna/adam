#Configuraciones iniciales de la raspberry
#Actualiza Raspberry
sudo apt update
sudo apt upgrade -y

#Instalar Docker
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh

#Agregar tu usuario al grupo docker
sudo usermod -aG docker $USER

#Reiniciar 
sudo reboot

#Verificar funcionamiento
docker ps



#Configuraciones de cámara

1. Open the configuration file for editing:

    sudo nano /boot/firmware/config.txt

2. Find the line camera_auto_detect=1 and change it to:

    camera_auto_detect=0

3. Locate the line [all] and add the following line below it:

    dtoverlay=imx708,cam0

# Configuraciones de I2C para ADS1115

1. Habilita I2C:

    sudo raspi-config nonint do_i2c 0

2. Reinicia la Raspberry:

    sudo reboot

3. Instala herramientas de diagnostico si hace falta:

    sudo apt install -y i2c-tools

4. Verifica que el ADS1115 aparezca en el bus:

    i2cdetect -y 1

Normalmente el ADS1115 aparece en `0x48`, `0x49`, `0x4A` o `0x4B`.
