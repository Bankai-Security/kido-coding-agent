plugins {
    alias(libs.plugins.kotlin.jvm)
    application
}

dependencies {
    implementation(libs.jackson.databind)
    implementation(libs.jackson.kotlin)
    implementation(libs.ktor.server.core)
    testImplementation(kotlin("test"))
}

application {
    mainClass.set("app.MainKt")
}
