plugins {
    id("com.android.application") version "9.5.3"
}

val uploadStore = providers.environmentVariable("VBOT_ANDROID_KEYSTORE")

fun signingValue(name: String): String =
    providers.environmentVariable(name).orNull?.takeIf { it.isNotBlank() }
        ?: error("Missing $name for Android upload signing")

android {
    namespace = "dev.vbot.android"
    compileSdk = 37

    defaultConfig {
        applicationId = "dev.vbot.android"
        minSdk = 26
        targetSdk = 37
        versionCode = 1
        versionName = "0.1.0"
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    if (uploadStore.isPresent) {
        signingConfigs.create("upload") {
            storeFile = file(uploadStore.get())
            storePassword = signingValue("VBOT_ANDROID_STORE_PASSWORD")
            keyAlias = signingValue("VBOT_ANDROID_KEY_ALIAS")
            keyPassword = signingValue("VBOT_ANDROID_KEY_PASSWORD")
        }
    }

    buildTypes {
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-dev"
        }
        // This private test APK has a separate installation and never uses Play signing.
        create("handy") {
            applicationIdSuffix = ".handy"
            versionNameSuffix = "-handy"
            signingConfig = signingConfigs.getByName("debug")
        }
        release {
            if (uploadStore.isPresent) signingConfig = signingConfigs.getByName("upload")
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
        }
    }
    for (build in listOf("debug", "release")) {
        sourceSets.named(build) { kotlin.directories += "src/standard/java" }
    }
}

androidComponents.beforeVariants(androidComponents.selector().withBuildType("handy")) { variant ->
    variant.hostTests[com.android.build.api.variant.HostTestBuilder.UNIT_TEST_TYPE]?.enable = true
}

dependencies {
    implementation("androidx.core:core:1.19.1")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("com.google.zxing:core:3.5.3")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20260814")
}
